//! The v2 view with four screens: Providers (the registry and onboarding ladder), New run
//! (vectors, gate or case runs), Runs (the report list, vectors summary and Case detail),
//! and Findings (the selected run's findings and coverage gaps).

use crate::v2_providers::{self, Provider};
use crate::v2_report::{self, Case, Hop, Outcomes, Report, Run};
use eframe::egui::{self, Color32, RichText, Visuals};
use serde_json::Value;
use std::collections::BTreeSet;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver, Sender};
use std::time::{Duration, SystemTime};

const PUBLISHED_KEY: &str = "v2.published_report";
/// Workflow roles in the order the vectors summary shows them.
const WORKFLOW_ROLES: [&str; 6] = ["create", "contribute", "resolve", "sign", "finalize", "extract"];

#[derive(Clone, Copy, Debug, PartialEq, Default)]
enum Tab {
    #[default]
    Providers,
    NewRun,
    Runs,
    Findings,
}

#[derive(Clone, Copy, PartialEq, Default)]
enum Mode {
    Vectors,
    Gate,
    #[default]
    Case,
}

#[derive(Clone, Copy, PartialEq, Default)]
enum Prevouts {
    #[default]
    Offline,
    Regtest,
}

#[derive(Default)]
pub struct State {
    loaded: bool,
    tab: Tab,
    runs: Vec<Run>,
    selected_run: Option<PathBuf>,
    selected_case: Option<String>,
    selected_hop: Option<usize>,
    providers: Option<Result<Vec<Provider>, String>>,
    published: String,
    mode: Mode,
    case_path: String,
    gate_project: Option<String>,
    budget: String,
    prevouts: Prevouts,
    preview: Option<(String, Vec<String>)>,
    job: Option<Job>,
    progress: String,
    message: String,
    error: Option<String>,
}

#[derive(Clone, PartialEq)]
enum Purpose {
    /// A vectors, gate or case run. Its report opens in Runs.
    Run,
    /// `gate --dry-run` for the named provider.
    Preview(String),
    /// `providers --json`.
    Providers,
}

struct Job {
    receiver: Receiver<Event>,
    started: SystemTime,
    purpose: Purpose,
}

enum Event {
    Progress(Value),
    Finished { code: i32, stdout: String, stderr: String },
}

/// What one frame's clicks ask for. Rendering only reads the state, and these
/// requests are applied after the frame.
#[derive(Default)]
struct Picks {
    run: Option<PathBuf>,
    case: Option<String>,
    hop: Option<usize>,
    tab: Option<Tab>,
    open_html: Option<PathBuf>,
}

pub fn show(ui: &mut egui::Ui, state: &mut State, root: &Path) {
    state.receive(root);
    if !state.loaded {
        state.reload(root);
    }
    if state.providers.is_none() && state.job.is_none() && matches!(state.tab, Tab::Providers | Tab::NewRun) {
        state.load_providers(root);
    }
    if state.job.is_some() {
        ui.ctx().request_repaint_after(Duration::from_millis(100));
    }
    ui.horizontal(|ui| {
        ui.selectable_value(&mut state.tab, Tab::Providers, "Providers");
        ui.selectable_value(&mut state.tab, Tab::NewRun, "New run");
        ui.selectable_value(&mut state.tab, Tab::Runs, "Runs");
        ui.selectable_value(&mut state.tab, Tab::Findings, "Findings");
    });
    status(ui, state);
    ui.separator();
    match state.tab {
        Tab::Providers => {
            egui::ScrollArea::vertical().show(ui, |ui| providers_screen(ui, state));
        }
        Tab::NewRun => {
            egui::ScrollArea::vertical().show(ui, |ui| new_run_screen(ui, state, root));
        }
        Tab::Runs => {
            let mut refresh = false;
            ui.horizontal(|ui| {
                ui.strong("Runs");
                refresh = ui.button("Refresh").clicked();
            });
            if refresh {
                state.reload(root);
            }
            let mut picks = Picks::default();
            egui::ScrollArea::vertical().show(ui, |ui| {
                run_list(ui, state, &mut picks);
                if let Some(Ok(report)) = state.current_run().map(|run| &run.report) {
                    if let Some(vectors) = report.vectors.as_ref().filter(|_| report.mode == "vectors") {
                        vectors_summary(ui, vectors);
                    }
                    case_list(ui, report, state.selected_case.as_deref(), &mut picks);
                }
                if let Some((run, report, case)) = state.current() {
                    case_detail(ui, run, report, case, state.selected_hop, &mut picks);
                }
            });
            state.apply(picks);
        }
        Tab::Findings => {
            let mut picks = Picks::default();
            egui::ScrollArea::vertical().show(ui, |ui| findings_screen(ui, state, &mut picks));
            state.apply(picks);
        }
    }
}

impl State {
    fn reload(&mut self, root: &Path) {
        self.runs = v2_report::load_runs(root);
        self.loaded = true;
    }

    /// Restores what survives a restart: the published report path.
    pub fn restore(&mut self, storage: Option<&dyn eframe::Storage>) {
        if let Some(published) = storage.and_then(|storage| storage.get_string(PUBLISHED_KEY)) {
            self.published = published;
        }
    }

    pub fn save(&self, storage: &mut dyn eframe::Storage) {
        storage.set_string(PUBLISHED_KEY, self.published.clone());
    }

    fn providers_loaded(&self) -> &[Provider] {
        match &self.providers {
            Some(Ok(providers)) => providers,
            _ => &[],
        }
    }

    fn current_run(&self) -> Option<&Run> {
        let dir = self.selected_run.as_ref()?;
        self.runs.iter().find(|run| &run.dir == dir)
    }

    fn current(&self) -> Option<(&Run, &Report, &Case)> {
        let run = self.current_run()?;
        let report = run.report.as_ref().ok()?;
        let id = self.selected_case.as_ref()?;
        let case = report.cases.iter().find(|case| &case.id == id)?;
        Some((run, report, case))
    }

    fn apply(&mut self, picks: Picks) {
        if let Some(dir) = picks.run {
            self.select_run(dir);
        }
        if let Some(tab) = picks.tab {
            self.tab = tab;
        }
        if let Some(id) = picks.case {
            self.selected_case = Some(id);
            self.selected_hop = None;
        }
        if let Some(index) = picks.hop {
            self.selected_hop = Some(index);
        }
        if let Some(dir) = picks.open_html {
            if let Err(error) = open_html(&dir) {
                self.error = Some(error);
            }
        }
    }

    /// Selects a run. A run with exactly one case selects that case, which is the
    /// usual shape of a `case run` result.
    fn select_run(&mut self, dir: PathBuf) {
        let only_case = match self.runs.iter().find(|run| run.dir == dir).map(|run| &run.report) {
            Some(Ok(report)) => match report.cases.as_slice() {
                [case] => Some(case.id.clone()),
                _ => None,
            },
            _ => None,
        };
        self.selected_run = Some(dir);
        self.selected_case = only_case;
        self.selected_hop = None;
    }

    fn load_providers(&mut self, root: &Path) {
        self.spawn(root, Purpose::Providers, providers_arguments(), "Reading the provider registry");
    }

    /// Starts the run for the mode on screen.
    fn start(&mut self, root: &Path) {
        let (args, label) = match self.mode {
            Mode::Vectors => (vectors_arguments(), "vectors".to_owned()),
            Mode::Gate => {
                let project = self.gate_project.clone().unwrap_or_default();
                let args = gate_arguments(&project, &self.budget, self.prevouts, false);
                (args, format!("gate for {project}"))
            }
            Mode::Case => {
                let case = self.case_path.trim().to_owned();
                (case_run_arguments(&case, self.prevouts), format!("case {case}"))
            }
        };
        self.message = format!("Running {label}.");
        self.spawn(root, Purpose::Run, args, &format!("Starting {label}"));
    }

    /// Lists the cases `gate --dry-run` would generate for the provider under test.
    fn preview(&mut self, root: &Path) {
        let project = self.gate_project.clone().unwrap_or_default();
        let args = gate_arguments(&project, &self.budget, self.prevouts, true);
        self.message = format!("Previewing cases for {project}.");
        self.spawn(root, Purpose::Preview(project), args, "Generating the case list");
    }

    fn spawn(&mut self, root: &Path, purpose: Purpose, args: Vec<String>, progress: &str) {
        let (sender, receiver) = mpsc::channel();
        let root = root.to_path_buf();
        self.job = Some(Job { receiver, started: SystemTime::now(), purpose });
        self.progress = progress.into();
        self.error = None;
        std::thread::spawn(move || {
            let (code, stdout, stderr) = run_cli(&root, &args, sender.clone())
                .unwrap_or_else(|error| (2, String::new(), error));
            let _ = sender.send(Event::Finished { code, stdout, stderr });
        });
    }

    fn receive(&mut self, root: &Path) {
        let Some(job) = &self.job else {
            return;
        };
        let mut outcome = None;
        while let Ok(event) = job.receiver.try_recv() {
            match event {
                Event::Progress(value) => self.progress = describe_progress(&value),
                Event::Finished { code, stdout, stderr } => {
                    outcome = Some((code, stdout, stderr));
                    break;
                }
            }
        }
        if let Some((code, stdout, stderr)) = outcome {
            if let Some(job) = self.job.take() {
                match job.purpose {
                    Purpose::Run => self.finish(root, job.started, code, &stdout, &stderr),
                    Purpose::Preview(project) => self.finish_preview(project, code, &stdout, &stderr),
                    Purpose::Providers => self.finish_providers(code, &stdout, &stderr),
                }
            }
        }
    }

    fn finish(&mut self, root: &Path, started: SystemTime, code: i32, stdout: &str, stderr: &str) {
        self.error = (code != 0).then(|| error_detail(code, stderr));
        let report = serde_json::from_str::<Value>(stdout)
            .ok()
            .and_then(|summary| summary["report"].as_str().map(|path| root.join(path)))
            .or_else(|| v2_report::report_written_since(root, started));
        self.reload(root);
        match (code, report) {
            // Exit 0 means every finding matches a rule, exit 1 means some do not.
            // Both write a report, so both open it.
            (0 | 1, Some(report)) => {
                if let Some(dir) = report.parent() {
                    self.select_run(dir.to_path_buf());
                }
                self.tab = Tab::Runs;
                self.message = if code == 0 {
                    "Run finished. Every finding matches a rule.".into()
                } else {
                    "Run finished with findings that no rule matches (exit 1).".into()
                };
            }
            (0 | 1, None) => {
                self.message = format!("Run finished, but no report.json was found under {}.", v2_report::RUNS_DIR);
            }
            _ => self.message = format!("Run failed (exit {code})."),
        }
    }

    fn finish_preview(&mut self, project: String, code: i32, stdout: &str, stderr: &str) {
        if code != 0 {
            self.message = format!("Preview failed (exit {code}).");
            self.error = Some(error_detail(code, stderr));
            return;
        }
        match preview_cases(stdout) {
            Ok(cases) => {
                self.message = format!("{} cases previewed for {project}.", cases.len());
                self.preview = Some((project, cases));
            }
            Err(error) => self.error = Some(error),
        }
    }

    fn finish_providers(&mut self, code: i32, stdout: &str, stderr: &str) {
        self.providers = Some(if code == 0 {
            v2_providers::parse(stdout)
        } else {
            Err(error_detail(code, stderr))
        });
    }
}

/// The first line of a failed command's stderr, or the exit code when it printed nothing.
fn error_detail(code: i32, stderr: &str) -> String {
    let detail = stderr.trim().trim_start_matches("error: ");
    if detail.is_empty() {
        format!("exit code {code} with no stderr output")
    } else {
        detail.to_owned()
    }
}

fn status(ui: &mut egui::Ui, state: &State) {
    if state.job.is_some() {
        ui.horizontal(|ui| {
            ui.spinner();
            ui.label(&state.progress);
        });
    }
    if !state.message.is_empty() {
        ui.label(&state.message);
    }
    if let Some(error) = &state.error {
        let color = ui.visuals().error_fg_color;
        ui.colored_label(color, error);
    }
}

fn providers_screen(ui: &mut egui::Ui, state: &mut State) {
    ui.horizontal(|ui| {
        ui.strong("Onboarding ladder");
        if ui.add_enabled(state.job.is_none(), egui::Button::new("Refresh")).clicked() {
            state.providers = None;
        }
    });
    let ladder = v2_providers::ladder(state.providers_loaded(), &state.published);
    v2_providers::ladder_strip(ui, &ladder);
    ui.horizontal(|ui| {
        ui.label("Published report");
        ui.add(
            egui::TextEdit::singleline(&mut state.published)
                .hint_text("path to the published matrix report.json")
                .desired_width(360.0),
        );
    });
    ui.separator();
    ui.strong("Providers");
    match &state.providers {
        None => {
            ui.label("The provider registry has not been read yet.");
        }
        Some(Err(error)) => {
            let color = ui.visuals().error_fg_color;
            ui.colored_label(color, error);
        }
        Some(Ok(providers)) if providers.is_empty() => {
            ui.label("The registry lists no providers.");
        }
        Some(Ok(providers)) => v2_providers::provider_table(ui, providers),
    }
}

fn new_run_screen(ui: &mut egui::Ui, state: &mut State, root: &Path) {
    ui.strong("New run");
    ui.horizontal(|ui| {
        ui.radio_value(&mut state.mode, Mode::Vectors, "Vectors");
        ui.radio_value(&mut state.mode, Mode::Gate, "Gate");
        ui.radio_value(&mut state.mode, Mode::Case, "Case");
    });
    match state.mode {
        Mode::Vectors => {
            ui.label("Replays the BIP-375 vectors against every installed provider and judges each valid and invalid vector. The report opens in Runs.");
        }
        Mode::Gate => gate_controls(ui, state),
        Mode::Case => case_controls(ui, state),
    }
    let idle = state.job.is_none();
    let ready = idle
        && match state.mode {
            Mode::Vectors => true,
            Mode::Gate => state.gate_project.is_some(),
            Mode::Case => !state.case_path.trim().is_empty(),
        };
    ui.horizontal(|ui| {
        if ui.add_enabled(ready, egui::Button::new("Start")).clicked() {
            state.start(root);
        }
        if state.mode == Mode::Gate && ui.add_enabled(ready, egui::Button::new("Preview cases")).clicked() {
            state.preview(root);
        }
    });
    if let (Mode::Gate, Some((project, cases))) = (state.mode, &state.preview) {
        ui.strong(format!("Generated cases for {project} ({})", cases.len()));
        egui::ScrollArea::vertical()
            .id_salt("v2-preview")
            .max_height(220.0)
            .show(ui, |ui| {
                for case in cases {
                    ui.monospace(case.as_str());
                }
            });
    }
}

fn gate_controls(ui: &mut egui::Ui, state: &mut State) {
    let installed: Vec<String> = state
        .providers_loaded()
        .iter()
        .filter(|provider| provider.installed)
        .map(|provider| provider.id.clone())
        .collect();
    ui.horizontal_wrapped(|ui| {
        ui.label("Provider under test");
        egui::ComboBox::from_id_salt("gate-provider")
            .selected_text(state.gate_project.as_deref().unwrap_or("choose a provider"))
            .show_ui(ui, |ui| {
                for id in &installed {
                    ui.selectable_value(&mut state.gate_project, Some(id.clone()), id.as_str());
                }
            });
        ui.label("Budget");
        ui.add(egui::TextEdit::singleline(&mut state.budget).hint_text("10m").desired_width(70.0));
        ui.radio_value(&mut state.prevouts, Prevouts::Offline, "Offline");
        ui.radio_value(&mut state.prevouts, Prevouts::Regtest, "Regtest");
    });
    if installed.is_empty() {
        ui.label("No installed providers are known yet. Open Providers to read the registry.");
    }
}

fn case_controls(ui: &mut egui::Ui, state: &mut State) {
    ui.horizontal_wrapped(|ui| {
        ui.label("Case file");
        ui.add(
            egui::TextEdit::singleline(&mut state.case_path)
                .hint_text("case YAML, relative to the repo root")
                .desired_width(360.0),
        );
        ui.radio_value(&mut state.prevouts, Prevouts::Offline, "Offline");
        ui.radio_value(&mut state.prevouts, Prevouts::Regtest, "Regtest");
    });
}

fn run_list(ui: &mut egui::Ui, state: &State, picks: &mut Picks) {
    if state.runs.is_empty() {
        ui.label(format!("No runs under {}/ yet. Start a run under New run.", v2_report::RUNS_DIR));
        return;
    }
    for run in &state.runs {
        match &run.report {
            Ok(report) => {
                let selected = state.selected_run.as_deref() == Some(run.dir.as_path());
                if ui.selectable_label(selected, run_title(run, report)).clicked() {
                    picks.run = Some(run.dir.clone());
                }
            }
            Err(error) => {
                let color = ui.visuals().error_fg_color;
                ui.colored_label(color, format!("{}: {error}", run.name()));
            }
        }
    }
}

fn run_title(run: &Run, report: &Report) -> String {
    let name = if report.run_id.is_empty() { run.name() } else { report.run_id.clone() };
    let findings: usize = report.cases.iter().map(|case| case.findings.len()).sum();
    format!("{name}   {}   {} cases, {findings} findings", report.started, report.cases.len())
}

/// The vectors-mode summary: outcomes per provider and workflow role, then judge agreement.
fn vectors_summary(ui: &mut egui::Ui, vectors: &v2_report::Vectors) {
    ui.strong("Vectors: outcomes per provider and role");
    ui.small("Each cell reads pass / differs / fail / unsupported. Fail is shown in the error color, differs in the warning color.");
    let roles: Vec<&str> = WORKFLOW_ROLES
        .iter()
        .copied()
        .filter(|role| vectors.roles.values().any(|by_role| by_role.contains_key(*role)))
        .collect();
    egui::Grid::new("v2-vectors").striped(true).show(ui, |ui| {
        ui.strong("Provider");
        for role in &roles {
            ui.strong(*role);
        }
        ui.end_row();
        for (provider, by_role) in &vectors.roles {
            ui.label(provider.as_str());
            for role in &roles {
                match by_role.get(*role) {
                    Some(outcomes) => {
                        let text = format!("{} / {} / {} / {}", outcomes.pass, outcomes.differs, outcomes.fail, outcomes.unsupported);
                        ui.label(colored(text, outcome_tone(ui.visuals(), outcomes)));
                    }
                    None => {
                        ui.label("-");
                    }
                }
            }
            ui.end_row();
        }
    });
    ui.strong("Judge agreement");
    ui.small("Votes that match, or miss, each vector's expected verdict.");
    egui::Grid::new("v2-judges").striped(true).show(ui, |ui| {
        for header in ["Judge", "Agree", "Disagree", "n/a", "Not comparable", "Error"] {
            ui.strong(header);
        }
        ui.end_row();
        for (judge, agreement) in &vectors.judges {
            let warn = (agreement.disagree > 0).then_some(ui.visuals().warn_fg_color);
            let error = (agreement.error > 0).then_some(ui.visuals().error_fg_color);
            ui.label(judge.as_str());
            ui.label(agreement.agree.to_string());
            ui.label(colored(agreement.disagree.to_string(), warn));
            ui.label(agreement.not_applicable.to_string());
            ui.label(agreement.not_comparable.to_string());
            ui.label(colored(agreement.error.to_string(), error));
            ui.end_row();
        }
    });
}

fn outcome_tone(visuals: &Visuals, outcomes: &Outcomes) -> Option<Color32> {
    if outcomes.fail > 0 {
        Some(visuals.error_fg_color)
    } else if outcomes.differs > 0 {
        Some(visuals.warn_fg_color)
    } else {
        None
    }
}

fn case_list(ui: &mut egui::Ui, report: &Report, selected: Option<&str>, picks: &mut Picks) {
    ui.strong("Cases");
    if report.cases.is_empty() {
        ui.label("This run has no cases.");
        return;
    }
    for case in &report.cases {
        let text = format!("{}   {}   {} findings", case.id, case.status, case.findings.len());
        let color = tone(ui.visuals(), &case.status);
        if ui.selectable_label(selected == Some(case.id.as_str()), colored(text, color)).clicked() {
            picks.case = Some(case.id.clone());
        }
    }
}

fn findings_screen(ui: &mut egui::Ui, state: &State, picks: &mut Picks) {
    let Some(run) = state.current_run() else {
        ui.label("Choose a run under Runs to list its findings.");
        return;
    };
    let report = match &run.report {
        Ok(report) => report,
        Err(error) => {
            let color = ui.visuals().error_fg_color;
            ui.colored_label(color, format!("{}: {error}", run.name()));
            return;
        }
    };
    ui.strong(run_title(run, report));
    let (unmatched, matched) = v2_report::split_findings(report);
    ui.strong(format!("Unmatched findings ({})", unmatched.len()));
    if unmatched.is_empty() {
        ui.label("No unmatched findings.");
    }
    for (case, finding) in &unmatched {
        let text = finding_text(case, finding);
        let color = tone(ui.visuals(), "finding");
        if ui.selectable_label(false, colored(text, color)).clicked() {
            picks.case = Some(case.id.clone());
            picks.tab = Some(Tab::Runs);
        }
        ui.small(finding.reason.as_str());
    }
    ui.strong(format!("Matched findings ({})", matched.len()));
    if matched.is_empty() {
        ui.label("No findings match a rule.");
    }
    for (case, finding) in &matched {
        let rule = finding.rule.as_deref().unwrap_or_default();
        if ui.selectable_label(false, format!("rule {rule}   {}", finding_text(case, finding))).clicked() {
            picks.case = Some(case.id.clone());
            picks.tab = Some(Tab::Runs);
        }
    }
    ui.strong(format!("Coverage gaps ({})", report.coverage.gaps.len()));
    if report.coverage.gaps.is_empty() {
        ui.label("No coverage gaps.");
    }
    for gap in &report.coverage.gaps {
        let reason = gap.reason.as_deref().unwrap_or("not installed");
        ui.label(format!("{}: {reason}. Would add {}.", gap.provider, gap.would_add));
    }
}

fn finding_text(case: &Case, finding: &v2_report::Finding) -> String {
    let hop = finding.hop.map_or_else(|| "-".to_owned(), |hop| hop.to_string());
    format!("{}   {}   hop {hop}   {}", case.id, finding.class, finding.provider)
}

fn case_detail(
    ui: &mut egui::Ui,
    run: &Run,
    report: &Report,
    case: &Case,
    selected_hop: Option<usize>,
    picks: &mut Picks,
) {
    let hop_index = selected_hop
        .filter(|index| *index < case.hops.len())
        .or_else(|| case.hops.iter().position(needs_attention));
    let judges = judge_names(case);
    ui.separator();
    ui.horizontal(|ui| {
        ui.heading(case.id.as_str());
        let color = tone(ui.visuals(), &case.status);
        ui.label(colored(format!("[{}]", case.status), color).strong());
        if ui.button("Open HTML report").clicked() {
            picks.open_html = Some(run.dir.clone());
        }
    });
    ui.label(describe_case(case));
    ui.small(format!(
        "Seed {}   Prevouts {}   Run {}   Checkouts {}",
        value_text(&case.seed),
        report.backend,
        report.run_id,
        checkout_state(report)
    ));
    ui.horizontal(|ui| {
        ui.add_enabled(false, egui::Button::new("Replay")).on_disabled_hover_text("Replay arrives in M4.");
        ui.add_enabled(false, egui::Button::new("Replay on regtest")).on_disabled_hover_text("Replay arrives in M4.");
    });
    ui.strong("Hops");
    hop_table(ui, case, &judges, hop_index, picks);
    ui.group(|ui| judge_panel(ui, case, hop_index.and_then(|index| case.hops.get(index))));
    ui.group(|ui| final_panel(ui, report, case));
    ui.group(|ui| artifact_listing(ui, &run.dir.join(&case.id)));
}

fn hop_table(ui: &mut egui::Ui, case: &Case, judges: &[String], selected: Option<usize>, picks: &mut Picks) {
    egui::Grid::new("v2-hops").striped(true).show(ui, |ui| {
        for header in ["#", "Role", "Provider", "Status", "Invariants"] {
            ui.strong(header);
        }
        for judge in judges {
            ui.strong(judge.as_str());
        }
        ui.end_row();
        for (index, hop) in case.hops.iter().enumerate() {
            let invariants = if hop.invariants.ok {
                ("ok".to_owned(), None)
            } else {
                ("fail".to_owned(), tone(ui.visuals(), "fail"))
            };
            let mut cells = vec![
                (hop.n.to_string(), None),
                (hop.role.clone(), None),
                (provider_of(hop).to_owned(), None),
                (hop.status.clone(), tone(ui.visuals(), &hop.status)),
                invariants,
            ];
            cells.extend(judges.iter().map(|judge| vote_cell(ui.visuals(), hop, judge)));
            if select_row(ui, selected == Some(index), &cells) {
                picks.hop = Some(index);
            }
            ui.end_row();
        }
    });
}

/// One clickable cell per column. Clicking any cell selects the hop.
fn select_row(ui: &mut egui::Ui, selected: bool, cells: &[(String, Option<Color32>)]) -> bool {
    let mut clicked = false;
    for (text, color) in cells {
        clicked |= ui.selectable_label(selected, colored(text.as_str(), *color)).clicked();
    }
    clicked
}

fn vote_cell(visuals: &Visuals, hop: &Hop, judge: &str) -> (String, Option<Color32>) {
    match hop.votes.iter().find(|vote| vote.judge == judge) {
        Some(vote) => (vote.verdict.clone(), tone(visuals, &vote.verdict)),
        None => ("-".to_owned(), None),
    }
}

fn judge_panel(ui: &mut egui::Ui, case: &Case, hop: Option<&Hop>) {
    let Some(hop) = hop else {
        ui.strong("Judge votes");
        ui.label("This case has no hops to show.");
        return;
    };
    let rejects = hop.votes.iter().filter(|vote| vote.verdict == "reject").count();
    let accepts = hop.votes.iter().filter(|vote| vote.verdict == "accept").count();
    let title = if rejects == 0 {
        "Judge votes"
    } else if accepts == 0 {
        "All judges reject"
    } else {
        "Judge split"
    };
    ui.strong(format!("{title}: hop {} {} on {}", hop.n, hop.role, provider_of(hop)));
    if hop.votes.is_empty() {
        ui.label("No judge votes were recorded for this hop.");
    }
    for vote in &hop.votes {
        ui.horizontal_wrapped(|ui| {
            let color = tone(ui.visuals(), &vote.verdict);
            ui.label(colored(vote.verdict.as_str(), color));
            ui.strong(vote.judge.as_str());
            if !vote.reason.is_empty() {
                ui.label(vote.reason.as_str());
            }
        });
    }
    if !hop.invariants.ok {
        let color = ui.visuals().error_fg_color;
        ui.colored_label(color, "Invariant failures:");
        for failure in &hop.invariants.failures {
            ui.colored_label(color, failure.as_str());
        }
    }
    for finding in case.findings.iter().filter(|finding| finding.hop == Some(hop.n)) {
        let rule = match finding.rule.as_deref() {
            Some(rule) if !rule.is_empty() => format!("rule {rule}"),
            _ => "no rule matches".to_owned(),
        };
        ui.label(format!("Attributed to {}: {} ({rule}). {}", finding.provider, finding.class, finding.reason));
    }
}

fn final_panel(ui: &mut egui::Ui, report: &Report, case: &Case) {
    ui.strong("Final transaction");
    let Some(result) = &case.final_result else {
        ui.label("No final transaction was recorded for this case.");
        return;
    };
    ui.label(format!("Script check: {}{}", result.script.verdict, with_reason(&result.script.reason)));
    for receiver in &result.receivers {
        ui.label(format!(
            "Receiver {}: {}, found {} of {} expected{}",
            receiver.provider,
            receiver.verdict,
            value_text(&receiver.found),
            value_text(&receiver.expected),
            with_reason(&receiver.reason)
        ));
    }
    let backend = report.backend.as_str();
    ui.label(format!("BIP-376 spend: {}", check_text(&result.spend, backend)));
    ui.label(format!("Mempool: {}", check_text(&result.mempool, backend)));
    ui.label(format!("Mined: {}", check_text(&result.mined, backend)));
}

fn artifact_listing(ui: &mut egui::Ui, dir: &Path) {
    ui.strong("Artifacts");
    ui.small(dir.display().to_string());
    match std::fs::read_dir(dir) {
        Ok(entries) => {
            let mut files: Vec<(String, u64)> = entries
                .filter_map(Result::ok)
                .filter_map(|entry| {
                    let size = entry.metadata().ok()?.len();
                    Some((entry.file_name().to_string_lossy().into_owned(), size))
                })
                .collect();
            files.sort();
            if files.is_empty() {
                ui.label("The artifact directory is empty.");
            }
            for (name, size) in files {
                ui.monospace(format!("{name}   {size} bytes"));
            }
        }
        Err(error) => {
            ui.label(format!("No artifact directory: {error}"));
        }
    }
}

/// egui's own warn and error colors for reject and error states, muted text for
/// n/a and skipped entries, and the default text color for everything else.
fn tone(visuals: &Visuals, word: &str) -> Option<Color32> {
    match word {
        "reject" | "finding" => Some(visuals.warn_fg_color),
        "error" | "fail" => Some(visuals.error_fg_color),
        "n/a" | "skipped" => Some(visuals.weak_text_color()),
        _ => None,
    }
}

fn colored(text: impl Into<String>, color: Option<Color32>) -> RichText {
    let text = RichText::new(text);
    match color {
        Some(color) => text.color(color),
        None => text,
    }
}

/// A hop that a reader should look at first: failed invariants, a provider error,
/// or a judge that rejected it.
fn needs_attention(hop: &Hop) -> bool {
    !hop.invariants.ok
        || hop.status == "error"
        || hop.votes.iter().any(|vote| vote.verdict == "reject" || vote.verdict == "error")
}

/// A judge hop names no provider, so it reads as a dash.
fn provider_of(hop: &Hop) -> &str {
    hop.provider.as_deref().unwrap_or("-")
}

fn judge_names(case: &Case) -> Vec<String> {
    let names: BTreeSet<&str> = case
        .hops
        .iter()
        .flat_map(|hop| hop.votes.iter().map(|vote| vote.judge.as_str()))
        .collect();
    names.into_iter().map(str::to_owned).collect()
}

fn describe_case(case: &Case) -> String {
    case.hops
        .iter()
        .map(|hop| format!("{} {}", hop.role, provider_of(hop)))
        .collect::<Vec<_>>()
        .join(" · ")
}

fn checkout_state(report: &Report) -> String {
    let total = report.checkouts.len();
    let dirty = report.checkouts.values().filter(|checkout| checkout.dirty).count();
    match (total, dirty) {
        (0, _) => "not recorded".into(),
        (_, 0) => format!("{total} clean"),
        _ => format!("{dirty} of {total} with uncommitted changes"),
    }
}

fn with_reason(reason: &str) -> String {
    if reason.is_empty() {
        String::new()
    } else {
        format!(": {reason}")
    }
}

fn value_text(value: &Value) -> String {
    match value {
        Value::Null => "-".into(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

/// A mempool, mining or spend check. A null value means the check did not run.
fn check_text(value: &Value, backend: &str) -> String {
    match value {
        Value::Null if backend == "offline" => "not run, offline".into(),
        Value::Null => "not run".into(),
        Value::Bool(true) => "yes".into(),
        Value::Bool(false) => "no".into(),
        other => value_text(other),
    }
}

fn describe_progress(event: &Value) -> String {
    let kind = event["event"].as_str().unwrap_or("progress");
    let fields: Vec<String> = ["id", "case", "n", "role", "provider", "status", "reason"]
        .iter()
        .filter_map(|key| event.get(*key))
        .map(value_text)
        .collect();
    format!("{kind} {}", fields.join(" ")).trim_end().to_owned()
}

/// Case ids from `gate --dry-run` stdout: a JSON array, or an object with a `cases` array.
fn preview_cases(stdout: &str) -> Result<Vec<String>, String> {
    let value: Value = serde_json::from_str(stdout).map_err(|error| format!("could not read the case list: {error}"))?;
    let cases = match &value {
        Value::Array(items) => items,
        Value::Object(map) => map
            .get("cases")
            .and_then(Value::as_array)
            .ok_or("the dry run printed no case list")?,
        _ => return Err("the dry run printed no case list".into()),
    };
    Ok(cases.iter().map(case_label).collect())
}

fn case_label(item: &Value) -> String {
    match item {
        Value::String(id) => id.clone(),
        other => other
            .get("id")
            .and_then(Value::as_str)
            .map_or_else(|| other.to_string(), str::to_owned),
    }
}

fn open_html(dir: &Path) -> Result<(), String> {
    let url = crate::report_url(&dir.join("report.html"))?;
    webbrowser::open(url.as_str()).map_err(|error| error.to_string())
}

fn python(root: &Path) -> PathBuf {
    let local = root.join(".venv/bin/python");
    if local.is_file() {
        local
    } else {
        PathBuf::from("python3")
    }
}

fn strings<const N: usize>(items: [&str; N]) -> Vec<String> {
    items.into_iter().map(str::to_string).collect()
}

fn providers_arguments() -> Vec<String> {
    strings(["-m", "sp_interop.cli", "providers", "--json"])
}

fn vectors_arguments() -> Vec<String> {
    // The vectors command has no --progress-json flag; its report opens when it finishes.
    strings(["-m", "sp_interop.cli", "vectors"])
}

/// A blank budget leaves the CLI default in place.
fn gate_arguments(project: &str, budget: &str, prevouts: Prevouts, dry_run: bool) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "gate", "--project", project]);
    let budget = budget.trim();
    if !budget.is_empty() {
        args.extend(strings(["--budget", budget]));
    }
    if prevouts == Prevouts::Regtest {
        args.extend(strings(["--chain", "regtest"]));
    }
    args.push(if dry_run { "--dry-run" } else { "--progress-json" }.to_owned());
    args
}

fn case_run_arguments(case: &str, prevouts: Prevouts) -> Vec<String> {
    let mut args = vec!["-m", "sp_interop.cli", "case", "run", case, "--progress-json"];
    if prevouts == Prevouts::Regtest {
        args.extend(["--chain", "regtest"]);
    }
    args.into_iter().map(str::to_string).collect()
}

/// Runs one `sp_interop.cli` command, forwarding its `--progress-json` events to `sender`.
/// Returns the exit code, stdout, and the stderr lines that were not progress events.
fn run_cli(root: &Path, args: &[String], sender: Sender<Event>) -> Result<(i32, String, String), String> {
    let mut command = Command::new(python(root));
    command
        .current_dir(root)
        .env("PYTHONPATH", root.join("src"))
        .env(
            "PATH",
            crate::cli_path(
                root,
                &std::env::var_os("PATH").unwrap_or_default(),
                std::env::var_os("HOME").as_deref(),
            )?,
        )
        .args(args);
    let mut child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("could not start the CLI: {error}"))?;
    let stderr = child.stderr.take().ok_or("missing CLI stderr")?;
    let stderr_reader = std::thread::spawn(move || {
        let mut problems = String::new();
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            match serde_json::from_str::<Value>(&line) {
                Ok(event) if event.get("event").is_some() => {
                    let _ = sender.send(Event::Progress(event));
                }
                _ => {
                    problems.push_str(&line);
                    problems.push('\n');
                }
            }
        }
        problems
    });
    let mut stdout = String::new();
    child
        .stdout
        .take()
        .ok_or("missing CLI stdout")?
        .read_to_string(&mut stdout)
        .map_err(|error| error.to_string())?;
    let status = child.wait().map_err(|error| error.to_string())?;
    let stderr = stderr_reader.join().unwrap_or_default();
    Ok((status.code().unwrap_or(2), stdout, stderr))
}

#[cfg(test)]
mod tests {
    use super::*;
    use eframe::egui::epaint::Shape;
    use serde_json::json;
    use std::collections::BTreeMap;

    const PROVIDERS: &str = include_str!("../tests/fixtures/providers-sample.json");
    const VECTORS: &str = include_str!("../tests/fixtures/report-vectors.json");

    fn text(shape: &Shape, texts: &mut Vec<String>) {
        match shape {
            Shape::Text(item) => texts.push(item.galley.text().to_owned()),
            Shape::Vec(shapes) => {
                for shape in shapes {
                    text(shape, texts);
                }
            }
            _ => {}
        }
    }

    /// Renders one frame of `state` at `width` and returns its text and right edge.
    fn render(state: &mut State, width: f32) -> (Vec<String>, f32) {
        let context = egui::Context::default();
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(width, 1100.0))),
            ..Default::default()
        };
        let mut right_edge = 0.0;
        let mut output = context.run_ui(input, |root_ui| {
            egui::CentralPanel::default().show(root_ui, |ui| {
                show(ui, state, Path::new("/nonexistent"));
                right_edge = ui.min_rect().right();
            });
        });
        let mut texts = Vec::new();
        for shape in &output.shapes {
            text(&shape.shape, &mut texts);
        }
        output.textures_delta.clear();
        (texts, right_edge)
    }

    /// A state with the providers already read and the vectors report selected.
    fn vectors_state(tab: Tab) -> State {
        let report = v2_report::parse(VECTORS).unwrap();
        let dir = PathBuf::from("/nonexistent/artifacts/v2/vectors");
        State {
            loaded: true,
            tab,
            runs: vec![Run { dir: dir.clone(), report: Ok(report) }],
            selected_run: Some(dir),
            providers: Some(v2_providers::parse(PROVIDERS)),
            ..Default::default()
        }
    }

    #[test]
    fn case_run_arguments_follow_the_documented_cli() {
        assert_eq!(
            case_run_arguments("scenarios/a.yaml", Prevouts::Offline),
            ["-m", "sp_interop.cli", "case", "run", "scenarios/a.yaml", "--progress-json"]
        );
        assert_eq!(
            case_run_arguments("scenarios/a.yaml", Prevouts::Regtest),
            ["-m", "sp_interop.cli", "case", "run", "scenarios/a.yaml", "--progress-json", "--chain", "regtest"]
        );
    }

    #[test]
    fn vectors_gate_and_providers_arguments_follow_the_documented_cli() {
        assert_eq!(vectors_arguments(), ["-m", "sp_interop.cli", "vectors"]);
        assert_eq!(providers_arguments(), ["-m", "sp_interop.cli", "providers", "--json"]);
        assert_eq!(
            gate_arguments("btclib", "10m", Prevouts::Offline, false),
            ["-m", "sp_interop.cli", "gate", "--project", "btclib", "--budget", "10m", "--progress-json"]
        );
        assert_eq!(
            gate_arguments("btclib", "  ", Prevouts::Regtest, false),
            ["-m", "sp_interop.cli", "gate", "--project", "btclib", "--chain", "regtest", "--progress-json"]
        );
        assert_eq!(
            gate_arguments("btclib", "2m", Prevouts::Offline, true),
            ["-m", "sp_interop.cli", "gate", "--project", "btclib", "--budget", "2m", "--dry-run"]
        );
    }

    #[test]
    fn dry_run_output_lists_case_ids_from_an_array_or_a_cases_object() {
        assert_eq!(preview_cases(r#"[{"id": "g-1"}, "g-2"]"#).unwrap(), ["g-1", "g-2"]);
        assert_eq!(preview_cases(r#"{"cases": [{"id": "g-3"}]}"#).unwrap(), ["g-3"]);
        assert!(preview_cases("not json").is_err());
        assert!(preview_cases(r#"{"other": 1}"#).is_err());
    }

    #[test]
    fn providers_job_keeps_the_listing_or_the_failure() {
        let mut state = State::default();
        state.finish_providers(0, PROVIDERS, "");
        assert_eq!(state.providers_loaded().len(), 4);
        state.finish_providers(2, "", "error: registry broke\n");
        assert!(matches!(&state.providers, Some(Err(error)) if error == "registry broke"));
        assert!(state.providers_loaded().is_empty());
    }

    #[test]
    fn preview_job_stores_the_cases_for_its_provider() {
        let mut state = State::default();
        state.finish_preview("btclib".into(), 0, r#"{"cases": [{"id": "g-1"}]}"#, "");
        assert_eq!(state.preview, Some(("btclib".into(), vec!["g-1".into()])));
        state.finish_preview("caravan".into(), 2, "", "error: no checkout\n");
        assert_eq!(state.error.as_deref(), Some("no checkout"));
    }

    #[test]
    fn progress_events_read_as_one_line() {
        let event = json!({"event": "hop", "n": 2, "role": "sign", "provider": "coldcard", "status": "ok"});
        assert_eq!(describe_progress(&event), "hop 2 sign coldcard ok");
    }

    #[test]
    fn nonzero_exit_shows_stderr_and_frees_the_job() {
        let (sender, receiver) = mpsc::channel();
        let mut state = State {
            job: Some(Job { receiver, started: SystemTime::now(), purpose: Purpose::Run }),
            ..Default::default()
        };
        sender
            .send(Event::Progress(json!({"event": "hop", "n": 1, "role": "create", "provider": "btclib", "status": "ok"})))
            .unwrap();
        sender
            .send(Event::Finished { code: 2, stdout: String::new(), stderr: "error: missing extract step\n".into() })
            .unwrap();
        state.receive(&std::env::temp_dir());
        assert!(state.job.is_none());
        assert_eq!(state.error.as_deref(), Some("missing extract step"));
        assert_eq!(state.message, "Run failed (exit 2).");
        assert_eq!(state.progress, "hop 1 create btclib ok");
    }

    #[test]
    fn finished_run_selects_its_report_and_the_single_case() {
        let root = std::env::temp_dir().join(format!("bip375-v2-finish-{}", std::process::id()));
        let report = root.join("artifacts/v2/run-1/report.json");
        std::fs::create_dir_all(report.parent().unwrap()).unwrap();
        std::fs::write(
            &report,
            format!(r#"{{"schema": "{}", "run_id": "run-1", "cases": [{{"id": "only", "status": "clean"}}]}}"#, v2_report::SCHEMA),
        )
        .unwrap();
        let (sender, receiver) = mpsc::channel();
        let mut state = State {
            job: Some(Job { receiver, started: SystemTime::UNIX_EPOCH, purpose: Purpose::Run }),
            ..Default::default()
        };
        sender
            .send(Event::Finished {
                code: 0,
                stdout: r#"{"report": "artifacts/v2/run-1/report.json"}"#.into(),
                stderr: String::new(),
            })
            .unwrap();
        state.receive(&root);
        assert_eq!(state.selected_run, Some(root.join("artifacts/v2/run-1")));
        assert_eq!(state.selected_case.as_deref(), Some("only"));
        assert_eq!(state.tab, Tab::Runs);
        assert!(state.error.is_none());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn case_detail_renders_the_judge_split_and_final_transaction_at_desktop_widths() {
        let report = v2_report::parse(include_str!("../tests/fixtures/report-sample.json")).unwrap();
        let dir = PathBuf::from("/nonexistent/artifacts/v2/run");
        let mut state = State {
            loaded: true,
            tab: Tab::Runs,
            runs: vec![Run { dir: dir.clone(), report: Ok(report) }],
            selected_run: Some(dir),
            selected_case: Some("sp-judge-split".into()),
            ..Default::default()
        };
        for width in [640.0, 900.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "sp-judge-split",
                "Judge split: hop 2 sign on coldcard",
                "output 1 script pubkey does not match the SP derivation",
                "Attributed to coldcard: judge-split (no rule matches). caravan rejects output 1",
                "Final transaction",
                "Script check: valid",
                "BIP-376 spend: not run, offline",
                "Open HTML report",
                "Replay",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Case detail overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn vectors_run_shows_the_provider_role_grid_and_judge_agreement_before_the_cases() {
        let mut state = vectors_state(Tab::Runs);
        for width in [640.0, 900.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "Vectors: outcomes per provider and role",
                "0 / 0 / 1 / 1",
                "3 / 1 / 0 / 0",
                "Judge agreement",
                "caravan",
                "Cases",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Vectors run overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn findings_screen_groups_unmatched_and_matched_and_lists_the_gap() {
        let mut state = vectors_state(Tab::Findings);
        let (texts, right_edge) = render(&mut state, 640.0);
        for expected in [
            "Unmatched findings (1)",
            "Matched findings (1)",
            "rule caravan-sighash-known   invalid-01   judge-split   hop 1   caravan",
            "spdk: checkout spdk is not present. Would add finalize, extract.",
        ] {
            assert!(texts.iter().any(|text| text == expected), "missing {expected:?}");
        }
        assert!(right_edge <= 640.0, "Findings overflows: {right_edge}");
    }

    #[test]
    fn providers_and_new_run_render_their_controls() {
        let mut state = State { loaded: true, tab: Tab::Providers, providers: Some(v2_providers::parse(PROVIDERS)), ..Default::default() };
        let (texts, right_edge) = render(&mut state, 640.0);
        for expected in ["Level 0", "Conformance", "Level 3", "not installed: checkout coldcard is not present", "btclib"] {
            assert!(texts.iter().any(|text| text == expected), "missing {expected:?}");
        }
        assert!(right_edge <= 640.0, "Providers overflows: {right_edge}");

        state.tab = Tab::NewRun;
        state.mode = Mode::Gate;
        let (texts, right_edge) = render(&mut state, 640.0);
        for expected in ["Vectors", "Gate", "Case", "Provider under test", "Budget", "Preview cases"] {
            assert!(texts.iter().any(|text| text == expected), "missing {expected:?}");
        }
        assert!(right_edge <= 640.0, "New run overflows: {right_edge}");
    }

    #[derive(Default)]
    struct MemoryStorage(BTreeMap<String, String>);

    impl eframe::Storage for MemoryStorage {
        fn get_string(&self, key: &str) -> Option<String> {
            self.0.get(key).cloned()
        }

        fn set_string(&mut self, key: &str, value: String) {
            self.0.insert(key.to_owned(), value);
        }

        fn remove_string(&mut self, key: &str) {
            self.0.remove(key);
        }

        fn flush(&mut self) {}
    }

    #[test]
    fn published_report_path_round_trips_through_app_storage() {
        let mut storage = MemoryStorage::default();
        let state = State { published: "reports/matrix.json".into(), ..Default::default() };
        state.save(&mut storage);
        let mut restored = State::default();
        let view: &dyn eframe::Storage = &storage;
        restored.restore(Some(view));
        assert_eq!(restored.published, "reports/matrix.json");
        let mut empty = State::default();
        empty.restore(None);
        assert!(empty.published.is_empty());
    }
}
