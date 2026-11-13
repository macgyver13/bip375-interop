//! The v2 view with five screens: Providers (the registry and onboarding ladder), New run
//! (vectors, gate or case runs), Runs (one run's overview, its selected case and the case
//! list), History (every run, filtered) and Rules (the findings.yaml rules and their hits).

use crate::v2_history;
use crate::v2_overview;
use crate::v2_delta;
use crate::v2_providers::{self, Provider};
use crate::v2_report::{self, Case, Hop, Outcomes, Report, Run};
use crate::v2_rules;
use eframe::egui::{self, Align, Color32, RichText, Visuals};
use eframe::egui::collapsing_header::CollapsingState;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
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
    History,
    Rules,
}

#[derive(Clone, Copy, PartialEq, Default)]
enum Mode {
    Vectors,
    Gate,
    Fuzz,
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
    /// Root causes the run overview has expanded, by cause key.
    open_causes: BTreeSet<String>,
    /// The rule whose recent runs the Rules screen lists.
    rule_open: Option<String>,
    /// The rules in findings.yaml, read on reload.
    rules: Option<Result<Vec<v2_rules::Rule>, String>>,
    history: v2_history::Filter,
    /// Set when a click selects a case. The next frame scrolls the case detail into view.
    scroll_to_detail: bool,
    providers: Option<Result<Vec<Provider>, String>>,
    /// The provider whose Source cell was clicked, and its delta panel's state.
    delta_provider: Option<String>,
    /// Index into the comparison baselines the delta panel compares with.
    delta_baseline: usize,
    delta: Option<Result<v2_delta::Delta, String>>,
    published: String,
    mode: Mode,
    /// Vectors mode: a `checkout@rev` target (blank: the bips checkout as it is), a bips
    /// spec revision (blank: the CLI default), a baseline vectors run, and judges only.
    vectors_target: String,
    vectors_spec: String,
    vectors_baseline: Option<PathBuf>,
    vectors_judges_only: bool,
    /// The last `vectors-diff` of two vectors runs picked in Runs.
    vector_diff: Option<VectorDiff>,
    case_path: String,
    /// Case files under cases/ and cases/pinned/, read on reload.
    cases: Vec<crate::v2_cases::CaseFile>,
    gate_project: Option<String>,
    budget: String,
    prevouts: Prevouts,
    fuzz_seed: String,
    fuzz_budget: String,
    fuzz_max_cases: String,
    fuzz_sample: f32,
    /// The pinned case name for Promote, prefilled with the selected case id.
    promote_name: String,
    /// Passes `--allow-dirty`, for checkouts with uncommitted work; such runs are not reproducible.
    allow_dirty: bool,
    preview: Option<(String, Vec<String>)>,
    job: Option<Job>,
    progress: String,
    message: String,
    error: Option<String>,
}

/// A comparison of two vectors runs already on disk: `after` is the run on screen.
struct VectorDiff {
    after: PathBuf,
    before: PathBuf,
    /// None while `vectors-diff` runs.
    changes: Option<Result<v2_report::Changes, String>>,
}

#[derive(Clone, PartialEq)]
enum Purpose {
    /// A vectors, gate or case run. Its report opens in Runs.
    Run,
    /// `gate --dry-run` for the named provider.
    Preview(String),
    /// `providers --json`.
    Providers,
    /// `providers --delta` for the provider in the delta panel.
    Delta,
    /// `replay` of one case. Its new report opens in Runs.
    Replay,
    /// `promote` of one case into cases/pinned.
    Promote,
    /// `vectors-diff` of two vectors runs.
    VectorDiff,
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

/// A case in a run: the run's report.json and the case id.
#[derive(Clone, Debug, PartialEq)]
struct CaseRef {
    report: PathBuf,
    case: String,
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
    /// The case to replay, and whether to replay it on regtest.
    replay: Option<(CaseRef, bool)>,
    promote: Option<CaseRef>,
    toggle_cause: Option<String>,
    /// A cause to expand in the run's overview, from a rule's hit on the Rules screen.
    open_cause: Option<String>,
    /// A vectors run to compare the vectors run on screen with.
    compare_with: Option<PathBuf>,
}

/// Returns true when the Providers delta panel asks for the Regression checks view.
pub fn show(ui: &mut egui::Ui, state: &mut State, root: &Path) -> bool {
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
    let before = state.tab;
    ui.horizontal(|ui| {
        for (tab, label) in [
            (Tab::Providers, "Providers"),
            (Tab::NewRun, "New run"),
            (Tab::Runs, "Runs"),
            (Tab::History, "History"),
            (Tab::Rules, "Rules"),
        ] {
            ui.selectable_value(&mut state.tab, tab, label);
        }
    });
    // Opening Runs selects the newest run, unless a run is already on screen from this visit.
    if state.tab == Tab::Runs && (before != Tab::Runs || state.current_run().is_none()) {
        state.select_newest();
    }
    status(ui, state);
    ui.separator();
    let mut open_regression = false;
    match state.tab {
        Tab::Providers => {
            egui::ScrollArea::vertical().show(ui, |ui| open_regression = providers_screen(ui, state, root));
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
            let idle = state.job.is_none();
            let scroll = std::mem::take(&mut state.scroll_to_detail);
            let mut promote_name = std::mem::take(&mut state.promote_name);
            egui::ScrollArea::vertical().show(ui, |ui| {
                let mut show_cases = false;
                if state.runs.is_empty() {
                    ui.label(format!("No runs under {}/ yet. Start a run under New run.", v2_report::RUNS_DIR));
                }
                if let Some(run) = state.current_run() {
                    match &run.report {
                        Ok(report) => {
                            let actions = v2_overview::show(ui, run, report, &state.runs, &state.open_causes);
                            show_cases = actions.show_cases;
                            if actions.open_html {
                                picks.open_html = Some(run.dir.clone());
                            }
                            picks.case = actions.case;
                            picks.toggle_cause = actions.toggle_cause;
                            picks.run = actions.pick_run;
                            if actions.more_history {
                                picks.tab = Some(Tab::History);
                            }
                            if let Some(vectors) = report.vectors.as_ref().filter(|_| report.mode == "vectors") {
                                let diff = state.vector_diff.as_ref().filter(|diff| diff.after == run.dir);
                                let vector_picks = vectors_summary(ui, run, report, vectors, &state.runs, diff, idle);
                                picks.case = picks.case.take().or(vector_picks.case);
                                picks.run = picks.run.take().or(vector_picks.run);
                                picks.compare_with = vector_picks.compare_with;
                            }
                        }
                        Err(error) => {
                            let color = ui.visuals().error_fg_color;
                            ui.colored_label(color, format!("{}: {error}", run.name()));
                        }
                    }
                }
                if let Some((run, report, case)) = state.current() {
                    let detail = CaseDetail { run, report, case, selected_hop: state.selected_hop, idle, scroll };
                    case_detail(ui, detail, &mut promote_name, &mut picks);
                }
                if let Some(Ok(report)) = state.current_run().map(|run| &run.report) {
                    coverage_gaps(ui, report);
                    if show_cases {
                        open_cases_section(ui.ctx(), ui.make_persistent_id(CASES_SECTION));
                    }
                    egui::CollapsingHeader::new(format!("All {} cases", report.cases.len()))
                        .id_salt(CASES_SECTION)
                        .default_open(false)
                        .show(ui, |ui| {
                            case_list(ui, report, state.selected_case.as_deref(), &mut picks);
                        });
                }
            });
            state.promote_name = promote_name;
            state.apply(picks, root);
        }
        Tab::History => {
            let mut open = None;
            egui::ScrollArea::vertical().show(ui, |ui| {
                open = v2_history::show(ui, &mut state.history, &state.runs);
                v2_history::unreadable(ui, &state.runs);
            });
            let mut picks = Picks::default();
            if let Some(dir) = open {
                picks.run = Some(dir);
                picks.tab = Some(Tab::Runs);
            }
            state.apply(picks, root);
        }
        Tab::Rules => {
            let mut picks = Picks::default();
            egui::ScrollArea::vertical().show(ui, |ui| {
                if let Some(rules) = &state.rules {
                    let hits = v2_rules::hits(&state.runs);
                    if let Some((dir, rule)) = v2_rules::show(ui, rules, &state.runs, &hits, &mut state.rule_open) {
                        picks.run = Some(dir);
                        picks.open_cause = Some(rule);
                        picks.tab = Some(Tab::Runs);
                    }
                }
            });
            state.apply(picks, root);
        }
    }
    open_regression
}

impl State {
    fn reload(&mut self, root: &Path) {
        self.runs = v2_report::load_runs(root);
        self.cases = crate::v2_cases::list_cases(root);
        self.rules = Some(v2_rules::load(root));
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

    fn apply(&mut self, picks: Picks, root: &Path) {
        if let Some(dir) = picks.run {
            self.select_run(dir);
        }
        if let Some(tab) = picks.tab {
            self.tab = tab;
        }
        if let Some(id) = picks.case {
            self.selected_hop = self
                .current_run()
                .and_then(|run| run.report.as_ref().ok())
                .and_then(|report| report.cases.iter().find(|case| case.id == id))
                .and_then(first_failing_hop);
            self.promote_name = id.clone();
            self.selected_case = Some(id);
            self.scroll_to_detail = true;
        }
        if let Some(key) = picks.open_cause {
            self.open_causes.insert(key);
        }
        if let Some(index) = picks.hop {
            self.selected_hop = Some(index);
        }
        if let Some(key) = picks.toggle_cause {
            if !self.open_causes.remove(&key) {
                self.open_causes.insert(key);
            }
        }
        if let Some(dir) = picks.open_html {
            if let Err(error) = open_html(&dir) {
                self.error = Some(error);
            }
        }
        if let Some((source, regtest)) = picks.replay {
            self.replay(root, &source, regtest);
        }
        if let Some(source) = picks.promote {
            self.promote(root, &source);
        }
        if let Some(before) = picks.compare_with {
            self.compare_vectors(root, before);
        }
    }

    /// Diffs the vectors run on screen against `before`, both already on disk.
    fn compare_vectors(&mut self, root: &Path, before: PathBuf) {
        let Some(after) = self.selected_run.clone() else {
            return;
        };
        let args = vectors_diff_arguments(&before.join(v2_report::REPORT_JSON), &after.join(v2_report::REPORT_JSON));
        self.vector_diff = Some(VectorDiff { after, before, changes: None });
        self.spawn(root, Purpose::VectorDiff, args, "Comparing vectors runs");
    }

    fn finish_vector_diff(&mut self, code: i32, stdout: &str, stderr: &str) {
        let changes = match (code, serde_json::from_str::<v2_report::Changes>(stdout)) {
            (0, Ok(changes)) => Ok(changes),
            (0, Err(error)) => Err(format!("vectors-diff output does not parse: {error}")),
            _ => Err(error_detail(code, stderr)),
        };
        if let Some(diff) = &mut self.vector_diff {
            diff.changes = Some(changes);
        }
    }

    /// Selects the newest readable run, as opening Runs does.
    fn select_newest(&mut self) {
        if let Some(dir) = self.runs.first().map(|run| run.dir.clone()) {
            self.select_run(dir);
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
        self.promote_name = only_case.clone().unwrap_or_default();
        self.selected_run = Some(dir);
        self.selected_case = only_case;
        self.selected_hop = None;
    }

    fn load_providers(&mut self, root: &Path) {
        self.spawn(root, Purpose::Providers, providers_arguments(), "Reading the provider registry");
    }

    /// Opens the delta panel for a provider and reads its delta against the chosen baseline.
    fn open_delta(&mut self, root: &Path, provider: String) {
        self.delta_provider = Some(provider);
        self.run_delta(root);
    }

    fn run_delta(&mut self, root: &Path) {
        let Some(provider) = self.delta_provider.clone() else {
            return;
        };
        let lock = crate::COMPARISON_BASELINES[self.delta_baseline].1;
        self.delta = None;
        self.spawn(root, Purpose::Delta, delta_arguments(&provider, lock), &format!("Comparing {provider}"));
    }

    fn delta_loading(&self) -> bool {
        self.job.as_ref().is_some_and(|job| job.purpose == Purpose::Delta)
    }

    /// Starts the run for the mode on screen.
    fn start(&mut self, root: &Path) {
        let (args, label) = match self.mode {
            Mode::Vectors => {
                let baseline = self.vectors_baseline.as_ref().map(|dir| dir.join(v2_report::REPORT_JSON));
                let args = vectors_arguments(
                    &self.vectors_target,
                    &self.vectors_spec,
                    baseline.as_deref(),
                    self.vectors_judges_only,
                );
                let target = self.vectors_target.trim();
                (args, if target.is_empty() { "vectors".to_owned() } else { format!("vectors {target}") })
            }
            Mode::Gate => {
                let project = self.gate_project.clone().unwrap_or_default();
                let args = gate_arguments(&project, &self.budget, self.prevouts, false);
                (args, format!("gate for {project}"))
            }
            Mode::Fuzz => {
                let args = fuzz_arguments(
                    &self.fuzz_seed,
                    &self.fuzz_budget,
                    &self.fuzz_max_cases,
                    self.fuzz_sample,
                    self.prevouts,
                );
                (args, format!("fuzz seed {}", self.fuzz_seed.trim()))
            }
            Mode::Case => {
                let case = self.case_path.trim().to_owned();
                (case_run_arguments(&case, self.prevouts), format!("case {case}"))
            }
        };
        self.message = format!("Running {label}.");
        self.spawn(root, Purpose::Run, args, &format!("Starting {label}"));
    }

    /// Replays one case from its run's report, on the case's own backend or on regtest.
    fn replay(&mut self, root: &Path, source: &CaseRef, regtest: bool) {
        let args = replay_arguments(&source.report, &source.case, regtest);
        self.message = format!("Replaying {}.", source.case);
        self.spawn(root, Purpose::Replay, args, &format!("Replaying case {}", source.case));
    }

    /// Writes the case into cases/pinned under the name in the Promote field.
    fn promote(&mut self, root: &Path, source: &CaseRef) {
        let args = promote_arguments(&source.report, &source.case, &self.promote_name);
        self.message = format!("Promoting {}.", source.case);
        self.spawn(root, Purpose::Promote, args, &format!("Promoting case {}", source.case));
    }

    /// Lists the cases `gate --dry-run` would generate for the provider under test.
    fn preview(&mut self, root: &Path) {
        let project = self.gate_project.clone().unwrap_or_default();
        let args = gate_arguments(&project, &self.budget, self.prevouts, true);
        self.message = format!("Previewing cases for {project}.");
        self.spawn(root, Purpose::Preview(project), args, "Generating the case list");
    }

    fn spawn(&mut self, root: &Path, purpose: Purpose, args: Vec<String>, progress: &str) {
        let args = with_allow_dirty(args, self.allow_dirty);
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

    /// True while a provider command runs; the header stays on this view until it ends.
    pub fn busy(&self) -> bool {
        self.job.is_some()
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
                    Purpose::Delta => self.finish_delta(code, &stdout, &stderr),
                    Purpose::Replay => self.finish_replay(root, code, &stdout, &stderr),
                    Purpose::Promote => self.finish_promote(code, &stdout, &stderr),
                    Purpose::VectorDiff => self.finish_vector_diff(code, &stdout, &stderr),
                }
            }
        }
    }

    fn finish(&mut self, root: &Path, started: SystemTime, code: i32, stdout: &str, stderr: &str) {
        let report = serde_json::from_str::<Value>(stdout)
            .ok()
            .and_then(|summary| summary["report"].as_str().map(|path| root.join(path)))
            .or_else(|| v2_report::report_written_since(root, started));
        // Exit 1 with a report is an outcome (unmatched findings), not a failure.
        self.error = (code != 0 && !(code == 1 && report.is_some())).then(|| error_detail(code, stderr));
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

    /// Like `finish`, but the outcome comes from the replay's stdout JSON.
    fn finish_replay(&mut self, root: &Path, code: i32, stdout: &str, stderr: &str) {
        let summary = serde_json::from_str::<Value>(stdout).ok();
        let report = summary
            .as_ref()
            .and_then(|summary| summary["report"].as_str())
            .map(|path| root.join(path));
        self.reload(root);
        match (code, report) {
            // Exit 0 and exit 1 both write the replay's report, as for a run.
            (0 | 1, Some(report)) => {
                self.error = None;
                if let Some(dir) = report.parent() {
                    self.select_run(dir.to_path_buf());
                }
                self.tab = Tab::Runs;
                self.message = summary.as_ref().map_or_else(|| "Replay finished.".into(), replay_outcome);
            }
            _ => {
                self.error = Some(error_detail(code, stderr));
                self.message = format!("Replay failed (exit {code}).");
            }
        }
    }

    fn finish_promote(&mut self, code: i32, stdout: &str, stderr: &str) {
        if code != 0 {
            self.message = format!("Promote was refused (exit {code}).");
            self.error = Some(error_detail(code, stderr));
            return;
        }
        match promote_summary(stdout) {
            Ok(message) => {
                self.error = None;
                self.message = message;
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

    fn finish_delta(&mut self, code: i32, stdout: &str, stderr: &str) {
        self.delta = Some(if code == 0 {
            v2_delta::parse(stdout)
        } else {
            Err(error_detail(code, stderr))
        });
    }
}

/// The first line of a failed command's stderr, or the exit code when it printed nothing.
fn error_detail(code: i32, stderr: &str) -> String {
    let detail = stderr.trim().trim_start_matches("error: ").trim_start_matches("sp-interop: ");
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

fn providers_screen(ui: &mut egui::Ui, state: &mut State, root: &Path) -> bool {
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
    let mut clicked = None;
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
        Some(Ok(providers)) => clicked = v2_providers::provider_table(ui, providers),
    }
    // A Source click is ignored while another job runs, since a job replaces the one before it.
    if let Some(provider) = clicked.filter(|_| state.job.is_none()) {
        state.open_delta(root, provider);
    }
    let Some(provider) = state.delta_provider.clone() else {
        return false;
    };
    let loading = state.delta_loading();
    let actions = v2_delta::show(ui, &provider, state.delta.as_ref(), &mut state.delta_baseline, loading);
    if actions.baseline_changed {
        state.run_delta(root);
    }
    actions.open_regression
}

fn new_run_screen(ui: &mut egui::Ui, state: &mut State, root: &Path) {
    ui.strong("New run");
    ui.checkbox(&mut state.allow_dirty, "Allow dirty checkouts (the run is marked non-reproducible)");
    ui.horizontal(|ui| {
        ui.radio_value(&mut state.mode, Mode::Vectors, "Vectors");
        ui.radio_value(&mut state.mode, Mode::Gate, "Gate");
        ui.radio_value(&mut state.mode, Mode::Fuzz, "Fuzz");
        ui.radio_value(&mut state.mode, Mode::Case, "Case");
    });
    match state.mode {
        Mode::Vectors => vectors_controls(ui, state),
        Mode::Gate => gate_controls(ui, state),
        Mode::Fuzz => {
            ui.label("Seeded random cases until the budget or the case limit stops the run. A finding that matches no rule is shrunk. The report opens in Runs.");
            fuzz_controls(ui, state);
        }
        Mode::Case => case_controls(ui, state),
    }
    let idle = state.job.is_none();
    let ready = idle
        && match state.mode {
            Mode::Vectors => true,
            Mode::Gate => state.gate_project.is_some(),
            Mode::Fuzz => fuzz_ready(state),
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

fn vectors_controls(ui: &mut egui::Ui, state: &mut State) {
    ui.label("Judges every valid and invalid vector and replays the workflow steps against every installed provider. The report opens in Runs.");
    ui.horizontal(|ui| {
        ui.label("Vectors");
        ui.add(egui::TextEdit::singleline(&mut state.vectors_target).hint_text("bips@2316@pr").desired_width(220.0))
            .on_hover_text("Blank runs the bips checkout as it is. Otherwise checkout@rev in bips or bip375-test-generator.");
    });
    ui.horizontal(|ui| {
        ui.label("Spec");
        ui.add(egui::TextEdit::singleline(&mut state.vectors_spec).hint_text("bips@master@origin").desired_width(220.0))
            .on_hover_text("The bips revision the reference judge runs at. Blank: the same bips commit for bips vectors, bips@master@origin for generator vectors.");
    });
    let label = |run: &Run| match &run.report {
        Ok(report) => format!("{} · {}", v2_overview::mode_label(report), report.run_id),
        Err(_) => run.name(),
    };
    let vector_runs: Vec<&Run> = state
        .runs
        .iter()
        .filter(|run| run.report.as_ref().is_ok_and(|report| report.mode == "vectors"))
        .collect();
    let selected = state
        .vectors_baseline
        .as_ref()
        .and_then(|dir| vector_runs.iter().find(|run| &run.dir == dir))
        .map_or_else(|| "None".to_owned(), |run| label(run));
    let mut baseline = state.vectors_baseline.clone();
    ui.horizontal(|ui| {
        ui.label("Compare with");
        egui::ComboBox::from_id_salt("v2-vectors-baseline").selected_text(selected).show_ui(ui, |ui| {
            ui.selectable_value(&mut baseline, None, "None");
            for run in &vector_runs {
                ui.selectable_value(&mut baseline, Some(run.dir.clone()), label(run));
            }
        });
    });
    state.vectors_baseline = baseline;
    ui.checkbox(&mut state.vectors_judges_only, "Judges only (skip the workflow role tier and its devices)");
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

fn fuzz_controls(ui: &mut egui::Ui, state: &mut State) {
    ui.horizontal_wrapped(|ui| {
        ui.label("Seed");
        ui.add(egui::TextEdit::singleline(&mut state.fuzz_seed).hint_text("0").desired_width(110.0));
        if ui.button("Random").clicked() {
            state.fuzz_seed = random_seed().to_string();
        }
        ui.label("Budget");
        ui.add(egui::TextEdit::singleline(&mut state.fuzz_budget).hint_text("10m").desired_width(70.0));
        ui.label("Max cases");
        ui.add(egui::TextEdit::singleline(&mut state.fuzz_max_cases).hint_text("none").desired_width(70.0));
        ui.radio_value(&mut state.prevouts, Prevouts::Offline, "Offline");
        ui.radio_value(&mut state.prevouts, Prevouts::Regtest, "Regtest");
    });
    // A regtest chain runs every case on regtest, so the sample only applies offline.
    ui.add_enabled_ui(state.prevouts == Prevouts::Offline, |ui| {
        ui.horizontal(|ui| {
            ui.label("Regtest sample");
            ui.add(egui::Slider::new(&mut state.fuzz_sample, 0.0..=1.0).fixed_decimals(2))
                .on_hover_text("Share of the offline cases that run on regtest instead.");
        });
    });
}

fn case_controls(ui: &mut egui::Ui, state: &mut State) {
    let installed: Option<Vec<String>> = match &state.providers {
        Some(Ok(providers)) => Some(providers.iter().filter(|p| p.installed).map(|p| p.id.clone()).collect()),
        _ => None,
    };
    // Providers a case needs that are not installed; empty when the list is not loaded yet.
    let missing = |case: &crate::v2_cases::CaseFile| -> Vec<String> {
        installed.as_ref().map_or_else(Vec::new, |installed| {
            case.providers().into_iter().filter(|p| !installed.iter().any(|i| i == p)).map(str::to_owned).collect()
        })
    };
    let selected = state.cases.iter().find(|case| case.path == state.case_path.trim());
    ui.horizontal_wrapped(|ui| {
        ui.label("Case");
        egui::ComboBox::from_id_salt("v2-case-pick")
            .width(360.0)
            .selected_text(selected.map_or("choose a case".to_owned(), |case| case.id.clone()))
            .show_ui(ui, |ui| {
                let mut group = "";
                for case in &state.cases {
                    let dir = if case.path.starts_with("cases/pinned/") { "Pinned (converted scenarios)" } else { "Cases" };
                    if dir != group {
                        ui.label(RichText::new(dir).weak());
                        group = dir;
                    }
                    let lacking = missing(case);
                    let mut text = RichText::new(&case.id);
                    if !lacking.is_empty() {
                        text = text.weak();
                    }
                    let hover = if lacking.is_empty() {
                        case.summary()
                    } else {
                        format!("{}\nNot installed: {}", case.summary(), lacking.join(", "))
                    };
                    if ui.selectable_label(state.case_path.trim() == case.path, text).on_hover_text(hover).clicked() {
                        state.case_path = case.path.clone();
                    }
                }
            });
        ui.radio_value(&mut state.prevouts, Prevouts::Offline, "Offline");
        ui.radio_value(&mut state.prevouts, Prevouts::Regtest, "Regtest");
    });
    if let Some(case) = selected {
        ui.label(RichText::new(case.summary()).weak());
        let lacking = missing(case);
        if !lacking.is_empty() {
            ui.colored_label(ui.visuals().warn_fg_color, format!("Needs providers that are not installed: {}", lacking.join(", ")));
        }
    }
    ui.horizontal_wrapped(|ui| {
        ui.label("or a case file");
        ui.add(
            egui::TextEdit::singleline(&mut state.case_path)
                .hint_text("case YAML, relative to the repo root")
                .desired_width(360.0),
        );
    });
}

/// What a click in the vectors summary asks for: a case in this run, or another run.
#[derive(Default)]
struct VectorPicks {
    case: Option<String>,
    run: Option<PathBuf>,
    compare_with: Option<PathBuf>,
}

/// Statuses that put a judge or provider on the wrong side of a vector.
const FAILING: [&str; 4] = ["disagree", "error", "fail", "differs"];

/// A change worth listing: a subject now on the wrong side, or one whose settled status
/// moved. A new vector handled correctly, or skipped, is not news.
fn notable(change: &v2_report::Change) -> bool {
    FAILING.contains(&change.after.as_str()) || (change.before != "missing" && change.after != "missing")
}

/// "6" when the baseline had the same count, "4 → 6" when it differs.
fn count_against(now: u64, was: Option<u64>) -> String {
    match was {
        Some(was) if was != now => format!("{was} → {now}"),
        _ => now.to_string(),
    }
}

/// The vectors-mode summary: where the vectors came from, outcomes per provider and
/// workflow role, judge agreement, then what changed against the baseline run.
fn vectors_summary(
    ui: &mut egui::Ui,
    run: &Run,
    report: &Report,
    vectors: &v2_report::Vectors,
    runs: &[Run],
    diff: Option<&VectorDiff>,
    idle: bool,
) -> VectorPicks {
    let mut picks = VectorPicks::default();
    // A run made with --baseline carries its changes; otherwise a comparison picked here.
    let baseline = match &vectors.changes {
        Some(changes) => {
            runs.iter().find(|other| other.report.as_ref().is_ok_and(|other| other.run_id == changes.baseline))
        }
        None => diff.and_then(|diff| runs.iter().find(|other| other.dir == diff.before)),
    };
    let was = baseline.and_then(|run| run.report.as_ref().ok()).and_then(|other| other.vectors.as_ref());
    for (title, revision) in [("Vectors from", &vectors.source), ("Reference judge at", &vectors.spec)] {
        if let Some(revision) = revision {
            ui.label(format!("{title} {} ({})", revision.target, short_commit(&revision.commit)));
        }
    }
    for warning in &vectors.warnings {
        ui.colored_label(ui.visuals().warn_fg_color, format!("Warning: {warning}"));
    }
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
    ui.small(if was.is_some() {
        "Votes that match, or miss, each vector's expected verdict. \"4 → 6\" is the baseline run, then this one."
    } else {
        "Votes that match, or miss, each vector's expected verdict."
    });
    egui::Grid::new("v2-judges").striped(true).show(ui, |ui| {
        for header in ["Judge", "Agree", "Disagree", "n/a", "Not comparable", "Error"] {
            ui.strong(header);
        }
        ui.end_row();
        for (judge, agreement) in &vectors.judges {
            let before = was.and_then(|was| was.judges.get(judge));
            let warn = (agreement.disagree > 0).then_some(ui.visuals().warn_fg_color);
            let error = (agreement.error > 0).then_some(ui.visuals().error_fg_color);
            ui.label(judge.as_str());
            ui.label(count_against(agreement.agree, before.map(|b| b.agree)));
            ui.label(colored(count_against(agreement.disagree, before.map(|b| b.disagree)), warn));
            ui.label(count_against(agreement.not_applicable, before.map(|b| b.not_applicable)));
            ui.label(count_against(agreement.not_comparable, before.map(|b| b.not_comparable)));
            ui.label(colored(count_against(agreement.error, before.map(|b| b.error)), error));
            ui.end_row();
        }
    });
    if let Some(changes) = &vectors.changes {
        changes_panel(ui, report, changes, baseline, &mut picks);
        return picks;
    }
    let others: Vec<&Run> = runs
        .iter()
        .filter(|other| other.dir != run.dir && other.report.as_ref().is_ok_and(|other| other.mode == "vectors"))
        .collect();
    if others.is_empty() {
        return picks;
    }
    ui.separator();
    let label = |other: &Run| match &other.report {
        Ok(report) => format!("{} · {}", v2_overview::mode_label(report), report.run_id),
        Err(_) => other.name(),
    };
    let mut chosen = diff.map(|diff| diff.before.clone());
    let selected = baseline.map_or_else(|| "Pick a vectors run".to_owned(), label);
    ui.horizontal(|ui| {
        ui.label("Compare with");
        ui.add_enabled_ui(idle, |ui| {
            egui::ComboBox::from_id_salt("v2-vectors-compare").selected_text(selected).show_ui(ui, |ui| {
                for other in &others {
                    ui.selectable_value(&mut chosen, Some(other.dir.clone()), label(other));
                }
            });
        });
    });
    if chosen != diff.map(|diff| diff.before.clone()) {
        picks.compare_with = chosen;
    }
    match diff.map(|diff| &diff.changes) {
        Some(None) => {
            ui.horizontal(|ui| {
                ui.spinner();
                ui.label("Comparing the two runs.");
            });
        }
        Some(Some(Err(error))) => {
            ui.colored_label(ui.visuals().error_fg_color, error.as_str());
        }
        Some(Some(Ok(changes))) => changes_panel(ui, report, changes, baseline, &mut picks),
        None => {}
    }
    picks
}

fn short_commit(commit: &str) -> &str {
    &commit[..commit.len().min(8)]
}

/// A vector as a link to its case in this run, or plain text when the run has no such case.
fn vector_link(ui: &mut egui::Ui, report: &Report, section: &str, description: &str, picks: &mut VectorPicks) {
    let text = format!("[{section}] {description}");
    match report.cases.iter().find(|case| case.kind == section && case.description == description) {
        Some(case) => {
            if ui.link(text).clicked() {
                picks.case = Some(case.id.clone());
            }
        }
        None => {
            ui.label(text);
        }
    }
}

/// What moved against the baseline run: per-subject status changes, vectors added and
/// removed, wrong-side statuses that persist, and vectors with a new PSBT only.
fn changes_panel(
    ui: &mut egui::Ui,
    report: &Report,
    changes: &v2_report::Changes,
    baseline: Option<&Run>,
    picks: &mut VectorPicks,
) {
    ui.separator();
    ui.strong(format!("Changes against {}", changes.baseline));
    match baseline {
        Some(run) => {
            if ui.link("Open the baseline run").clicked() {
                picks.run = Some(run.dir.clone());
            }
        }
        None => {
            ui.small(format!("The baseline run is not under {}/.", v2_report::RUNS_DIR));
        }
    }
    let notable: Vec<&v2_report::Change> = changes.items.iter().filter(|change| notable(change)).collect();
    if notable.is_empty() && changes.added.is_empty() && changes.removed.is_empty() {
        ui.label("No judge or provider changed its status on any vector.");
    }
    let mut subjects: BTreeMap<&str, Vec<&v2_report::Change>> = BTreeMap::new();
    for change in notable {
        subjects.entry(change.subject.as_str()).or_default().push(change);
    }
    let warn = ui.visuals().warn_fg_color;
    let error = ui.visuals().error_fg_color;
    for (subject, list) in subjects {
        ui.strong(subject);
        let errors: Vec<&&v2_report::Change> = list.iter().filter(|change| change.after == "error").collect();
        if let Some(first) = errors.first() {
            let last_line = first.reason.trim().lines().last().unwrap_or_default();
            ui.colored_label(error, format!("{} vectors errored: {last_line}", errors.len()));
        }
        for change in list.iter().filter(|change| change.after != "error") {
            vector_link(ui, report, &change.section, &change.description, picks);
            let failing = FAILING.contains(&change.after.as_str());
            let mut line = format!("{} → {}", change.before, change.after);
            if failing && !change.reason.is_empty() {
                line.push_str(&format!(" ({})", change.reason));
            }
            ui.indent(("change", subject, &change.description), |ui| {
                ui.label(colored(line, failing.then_some(warn)));
            });
        }
    }
    if !changes.added.is_empty() {
        ui.strong(format!("Added vectors ({})", changes.added.len()));
        for vector in &changes.added {
            vector_link(ui, report, &vector.section, &vector.description, picks);
        }
    }
    if !changes.removed.is_empty() {
        ui.strong(format!("Removed vectors ({})", changes.removed.len()));
        for vector in &changes.removed {
            ui.label(format!("[{}] {}", vector.section, vector.description));
        }
    }
    if !changes.persisting.is_empty() {
        egui::CollapsingHeader::new(format!("Still on the wrong side, unchanged ({})", changes.persisting.len()))
            .id_salt("v2-vectors-persisting")
            .default_open(true)
            .show(ui, |ui| {
                for entry in &changes.persisting {
                    ui.strong(entry.subject.as_str());
                    vector_link(ui, report, &entry.section, &entry.description, picks);
                    let mut line = entry.status.clone();
                    if !entry.reason.is_empty() {
                        line.push_str(&format!(" ({})", entry.reason));
                    }
                    ui.indent(("persisting", &entry.subject, &entry.description), |ui| {
                        ui.label(colored(line, Some(warn)));
                    });
                }
            });
    }
    if !changes.psbt_changed.is_empty() {
        egui::CollapsingHeader::new(format!(
            "{} vectors have a new PSBT and no status change",
            changes.psbt_changed.len()
        ))
        .id_salt("v2-vectors-psbt-changed")
        .default_open(false)
        .show(ui, |ui| {
            for vector in &changes.psbt_changed {
                vector_link(ui, report, &vector.section, &vector.description, picks);
            }
        });
    }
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

/// The id of the collapsing "Cases" section under the run overview.
const CASES_SECTION: &str = "v2-cases";

/// Opens the Cases section, which the overview's "All N cases" button asks for.
fn open_cases_section(ctx: &egui::Context, id: egui::Id) {
    let mut section = CollapsingState::load_with_default_open(ctx, id, false);
    section.set_open(true);
    section.store(ctx);
}

fn case_list(ui: &mut egui::Ui, report: &Report, selected: Option<&str>, picks: &mut Picks) {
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
        if !case.label.is_empty() {
            ui.label(RichText::new(case.label.as_str()).weak());
        }
    }
}

/// The case on screen and what its buttons may act on.
struct CaseDetail<'a> {
    run: &'a Run,
    report: &'a Report,
    case: &'a Case,
    selected_hop: Option<usize>,
    /// False while a job runs, so Replay and Promote stay disabled.
    idle: bool,
    /// Scroll the header into view this frame.
    scroll: bool,
}

fn case_detail(ui: &mut egui::Ui, detail: CaseDetail, promote_name: &mut String, picks: &mut Picks) {
    let CaseDetail { run, report, case, selected_hop, idle, scroll } = detail;
    let hop_index = selected_hop.filter(|index| *index < case.hops.len()).or_else(|| first_failing_hop(case));
    let judges = judge_names(case);
    let source = CaseRef { report: run.dir.join(v2_report::REPORT_JSON), case: case.id.clone() };
    ui.separator();
    let header = ui.horizontal(|ui| {
        ui.heading(case.id.as_str());
        let color = tone(ui.visuals(), &case.status);
        ui.label(colored(format!("[{}]", case.status), color).strong());
        if ui.button("Open HTML report").clicked() {
            picks.open_html = Some(run.dir.clone());
        }
    });
    if scroll {
        header.response.scroll_to_me(Some(Align::TOP));
    }
    ui.label(describe_case(case));
    ui.small(format!(
        "Seed {}   Backend {}   Run {}   Checkouts {}",
        value_text(&case.seed),
        case_backend(case, report),
        report.run_id,
        checkout_state(report)
    ));
    ui.horizontal(|ui| {
        let replay = ui.add_enabled(idle, egui::Button::new("Replay")).on_disabled_hover_text(RUNNING);
        if replay.clicked() {
            picks.replay = Some((source.clone(), false));
        }
        let regtest = ui.add_enabled(idle, egui::Button::new("Replay on regtest")).on_disabled_hover_text(RUNNING);
        if regtest.clicked() {
            picks.replay = Some((source.clone(), true));
        }
    });
    ui.horizontal(|ui| {
        ui.label("Pinned name");
        ui.add(egui::TextEdit::singleline(promote_name).hint_text(case.id.as_str()).desired_width(200.0));
        let promote = ui.add_enabled(idle, egui::Button::new("Promote")).on_disabled_hover_text(RUNNING);
        if promote.clicked() {
            picks.promote = Some(source.clone());
        }
    });
    ui.small("Promote writes cases/pinned/NAME.yaml from the case, or from its shrunk spec when it has one.");
    ui.strong("Hops");
    hop_table(ui, case, &judges, hop_index, picks);
    ui.group(|ui| judge_panel(ui, case, hop_index.and_then(|index| case.hops.get(index))));
    ui.group(|ui| final_panel(ui, report, case));
    if let Some(shrunk) = &case.shrunk {
        shrunk_panel(ui, shrunk, &source, idle, picks);
    }
    ui.group(|ui| artifact_listing(ui, &run.dir.join(&case.id)));
}

const RUNNING: &str = "A run is in progress.";

/// The fuzzer's shrunk spec and how many attempts it took, with Promote shrunk.
fn shrunk_panel(ui: &mut egui::Ui, shrunk: &v2_report::Shrunk, source: &CaseRef, idle: bool, picks: &mut Picks) {
    egui::CollapsingHeader::new("Shrunk case").default_open(true).show(ui, |ui| {
        ui.label(format!("Shrunk in {} attempts. The spec below is the one Promote writes.", shrunk.attempts));
        ui.monospace(spec_text(&shrunk.spec));
        let promote = ui.add_enabled(idle, egui::Button::new("Promote shrunk")).on_disabled_hover_text(RUNNING);
        if promote.clicked() {
            picks.promote = Some(source.clone());
        }
    });
}

/// A JSON spec as YAML-ish lines: "key: value", nested keys indented by two spaces,
/// and list items marked with a dash.
fn spec_text(value: &Value) -> String {
    let mut lines = Vec::new();
    spec_lines(value, 0, &mut lines);
    lines.join("\n")
}

fn spec_lines(value: &Value, indent: usize, lines: &mut Vec<String>) {
    let pad = "  ".repeat(indent);
    match value {
        Value::Object(map) => {
            for (key, item) in map {
                match inline_text(item) {
                    Some(text) => lines.push(format!("{pad}{key}: {text}")),
                    None => {
                        lines.push(format!("{pad}{key}:"));
                        spec_lines(item, indent + 1, lines);
                    }
                }
            }
        }
        Value::Array(items) => {
            for item in items {
                match inline_text(item) {
                    Some(text) => lines.push(format!("{pad}- {text}")),
                    None => {
                        let mut nested = Vec::new();
                        spec_lines(item, indent + 1, &mut nested);
                        // The dash replaces the indent on the first line: "  - key: value".
                        if let Some(first) = nested.first_mut() {
                            *first = format!("{pad}- {}", first.trim_start());
                        }
                        lines.extend(nested);
                    }
                }
            }
        }
        scalar => lines.push(format!("{pad}{}", inline_text(scalar).unwrap_or_default())),
    }
}

/// The text of a scalar or an empty container. A non-empty object or array is None.
fn inline_text(value: &Value) -> Option<String> {
    match value {
        Value::Object(map) if map.is_empty() => Some("{}".into()),
        Value::Array(items) if items.is_empty() => Some("[]".into()),
        Value::Object(_) | Value::Array(_) => None,
        Value::Null => Some("null".into()),
        scalar => Some(value_text(scalar)),
    }
}

fn hop_table(ui: &mut egui::Ui, case: &Case, judges: &[String], selected: Option<usize>, picks: &mut Picks) {
    let (main, spend): (Vec<usize>, Vec<usize>) = (0..case.hops.len()).partition(|&index| !is_spend(&case.hops[index]));
    egui::Grid::new("v2-hops").striped(true).show(ui, |ui| {
        for header in ["#", "Role", "Provider", "Status", "Note", "Invariants"] {
            ui.strong(header);
        }
        for judge in judges {
            ui.strong(judge.as_str());
        }
        ui.end_row();
        for index in main {
            hop_row(ui, &case.hops[index], index, judges, selected == Some(index), picks);
        }
        if !spend.is_empty() {
            ui.strong("Spend");
            ui.end_row();
            for index in spend {
                hop_row(ui, &case.hops[index], index, judges, selected == Some(index), picks);
            }
        }
    });
}

fn hop_row(ui: &mut egui::Ui, hop: &Hop, index: usize, judges: &[String], selected: bool, picks: &mut Picks) {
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
        (hop.note.clone().unwrap_or_default(), None),
        invariants,
    ];
    cells.extend(judges.iter().map(|judge| vote_cell(ui.visuals(), hop, judge)));
    if select_row(ui, selected, &cells) {
        picks.hop = Some(index);
    }
    ui.end_row();
}

/// One clickable cell per column. Clicking any cell selects the hop.
pub fn select_row(ui: &mut egui::Ui, selected: bool, cells: &[(String, Option<Color32>)]) -> bool {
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

/// Right-click "Copy" on any widget, for text egui will not let you drag-select.
pub(crate) fn copy_menu(response: &egui::Response, text: &str) {
    response.context_menu(|ui| {
        if ui.button("Copy").clicked() {
            ui.ctx().copy_text(text.to_owned());
            ui.close();
        }
    });
}

/// A label whose text can also be copied from its right-click menu.
pub(crate) fn copyable(ui: &mut egui::Ui, text: impl Into<egui::WidgetText>, plain: &str) -> egui::Response {
    let response = ui.label(text);
    copy_menu(&response, plain);
    response
}

/// The judge panel's text as plain lines, for its Copy button.
fn judge_panel_text(case: &Case, hop: &Hop) -> String {
    let mut lines: Vec<String> = hop.votes.iter()
        .map(|vote| format!("{} {}: {}", vote.verdict, vote.judge, vote.reason))
        .collect();
    lines.extend(hop.invariants.failures.iter().map(|failure| format!("invariant: {failure}")));
    lines.extend(case.findings.iter().filter(|finding| finding.hop == Some(hop.n)).map(|finding| {
        format!("{} at {} ({}): {}", finding.class, finding.provider, finding.rule.as_deref().unwrap_or("no rule"), finding.reason)
    }));
    lines.join("\n")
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
    ui.horizontal(|ui| {
        ui.strong(format!("{title}: hop {} {} on {}", hop.n, hop.role, provider_of(hop)));
        if ui.small_button("Copy").on_hover_text("Copy every judge's verdict and reason").clicked() {
            ui.ctx().copy_text(judge_panel_text(case, hop));
        }
    });
    if hop.votes.is_empty() {
        ui.label("No judge votes were recorded for this hop.");
    }
    for vote in &hop.votes {
        ui.horizontal_wrapped(|ui| {
            let color = tone(ui.visuals(), &vote.verdict);
            ui.label(colored(vote.verdict.as_str(), color));
            ui.strong(vote.judge.as_str());
            if !vote.reason.is_empty() {
                copyable(ui, vote.reason.as_str(), &vote.reason);
            }
        });
    }
    if !hop.invariants.ok {
        let color = ui.visuals().error_fg_color;
        ui.colored_label(color, "Invariant failures:");
        for failure in &hop.invariants.failures {
            copyable(ui, RichText::new(failure.as_str()).color(color), failure);
        }
    }
    for finding in case.findings.iter().filter(|finding| finding.hop == Some(hop.n)) {
        let rule = match finding.rule.as_deref() {
            Some(rule) if !rule.is_empty() => format!("rule {rule}"),
            _ => "no rule matches".to_owned(),
        };
        let text = format!("Attributed to {}: {} ({rule}). {}", finding.provider, finding.class, finding.reason);
        copyable(ui, text.as_str(), &text);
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
    let backend = case_backend(case, report);
    ui.label(format!("BIP-376 spend: {}", spend_text(&result.spend, backend)));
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
/// The hop a case opens on: the first that needs attention, else the first hop.
fn first_failing_hop(case: &Case) -> Option<usize> {
    case.hops.iter().position(needs_attention).or((!case.hops.is_empty()).then_some(0))
}

/// Coverage gaps the run recorded, collapsed. A gap names what a provider would add.
fn coverage_gaps(ui: &mut egui::Ui, report: &Report) {
    egui::CollapsingHeader::new(format!("Coverage gaps ({})", report.coverage.gaps.len()))
        .id_salt("v2-gaps")
        .default_open(false)
        .show(ui, |ui| {
            if report.coverage.gaps.is_empty() {
                ui.label("No coverage gaps.");
            }
            for gap in &report.coverage.gaps {
                let reason = gap.reason.as_deref().unwrap_or("not installed");
                ui.label(format!("{}: {reason}. Would add {}.", gap.provider, gap.what_it_adds()));
            }
        });
}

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

pub fn value_text(value: &Value) -> String {
    match value {
        Value::Null => "-".into(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

/// The backend a case ran on. Reports without a per-case backend fall back to the run's.
fn case_backend<'a>(case: &'a Case, report: &'a Report) -> &'a str {
    if case.backend.is_empty() {
        &report.backend
    } else {
        &case.backend
    }
}

/// The BIP-376 spend verdict and reason from `final.spend`, or the same "not run" text
/// the other checks use when the spend block is absent.
fn spend_text(spend: &Value, backend: &str) -> String {
    match spend["verdict"].as_str() {
        Some(verdict) => format!("{verdict}{}", with_reason(spend["reason"].as_str().unwrap_or_default())),
        None => check_text(spend, backend),
    }
}

/// A hop after the transaction is final, grouped under the Spend heading.
fn is_spend(hop: &Hop) -> bool {
    hop.phase.as_deref() == Some("spend")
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

/// A fuzz run needs a seed, a budget, and a case limit that is blank or a whole number.
fn fuzz_ready(state: &State) -> bool {
    let max_cases = state.fuzz_max_cases.trim();
    state.fuzz_seed.trim().parse::<u64>().is_ok()
        && !state.fuzz_budget.trim().is_empty()
        && (max_cases.is_empty() || max_cases.parse::<u64>().is_ok())
}

/// A seed from the process's random hasher state, short enough to read and retype.
fn random_seed() -> u64 {
    use std::hash::{BuildHasher, Hasher};
    std::collections::hash_map::RandomState::new().build_hasher().finish() % 1_000_000
}

/// The message for a finished replay, from its stdout JSON.
fn replay_outcome(summary: &Value) -> String {
    let case = summary["case"].as_str().unwrap_or("the case");
    let status = summary["status"].as_str().unwrap_or("-");
    match summary["reproduced"].as_bool() {
        Some(true) => format!("Replay reproduced {case}: {status}."),
        Some(false) => format!(
            "Replay did not reproduce {case}. The original was {}, the replay is {status}.",
            summary["original_status"].as_str().unwrap_or("-")
        ),
        None => format!("Replay finished: {case} is {status}."),
    }
}

/// The message for a promote that wrote its file, from the command's stdout JSON.
fn promote_summary(stdout: &str) -> Result<String, String> {
    let written: Value =
        serde_json::from_str(stdout).map_err(|error| format!("could not read the promote result: {error}"))?;
    match (written["case"].as_str(), written["path"].as_str(), written["spec"].as_str()) {
        (Some(case), Some(path), Some(spec)) => Ok(format!("Promoted {case} from the {spec} spec to {path}.")),
        _ => Err("the promote result names no file".into()),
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
    strings(["-m", "sp_interop.cli", "providers", "--json", "--hello"])
}

/// The delta of one provider's checkout against a baseline lock, relative to the repo root.
fn delta_arguments(provider: &str, lock: &str) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "providers", "--delta"]);
    args.extend([provider.to_owned(), "--baseline-lock".to_owned(), lock.to_owned(), "--json".to_owned()]);
    args
}

fn vectors_diff_arguments(before: &Path, after: &Path) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "vectors-diff"]);
    args.extend([before.display().to_string(), after.display().to_string(), "--json".to_owned()]);
    args
}

/// Blank target and spec leave the CLI defaults in place.
fn vectors_arguments(target: &str, spec: &str, baseline: Option<&Path>, judges_only: bool) -> Vec<String> {
    // The vectors command has no --progress-json flag; its report opens when it finishes.
    let mut args = strings(["-m", "sp_interop.cli", "vectors"]);
    for (flag, value) in [("--vectors", target.trim()), ("--spec", spec.trim())] {
        if !value.is_empty() {
            args.extend([flag.to_owned(), value.to_owned()]);
        }
    }
    if let Some(baseline) = baseline {
        args.extend(["--baseline".to_owned(), baseline.display().to_string()]);
    }
    if judges_only {
        args.push("--judges-only".to_owned());
    }
    args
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

/// Seeded random cases. A regtest chain runs every case on regtest; an offline run sends
/// the sample fraction instead, since the CLI rejects both at once. A blank limit is omitted.
fn fuzz_arguments(seed: &str, budget: &str, max_cases: &str, sample: f32, prevouts: Prevouts) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "fuzz", "--seed", seed.trim(), "--budget", budget.trim()]);
    if prevouts == Prevouts::Regtest {
        args.extend(strings(["--chain", "regtest"]));
    } else {
        args.extend(["--regtest-sample".to_owned(), format!("{sample:.2}")]);
    }
    let max_cases = max_cases.trim();
    if !max_cases.is_empty() {
        args.extend(strings(["--max-cases", max_cases]));
    }
    args.push("--progress-json".to_owned());
    args
}

/// Replays one case alone. Without a chain the case runs on the backend its report recorded.
fn replay_arguments(report: &Path, case: &str, regtest: bool) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "replay"]);
    args.push(report.display().to_string());
    args.push(case.to_owned());
    if regtest {
        args.extend(strings(["--chain", "regtest"]));
    }
    args
}

/// Promotes a case under the given name. A blank name leaves the CLI default, the case id.
fn promote_arguments(report: &Path, case: &str, name: &str) -> Vec<String> {
    let mut args = strings(["-m", "sp_interop.cli", "promote"]);
    args.push(report.display().to_string());
    args.push(case.to_owned());
    let name = name.trim();
    if !name.is_empty() {
        args.extend(strings(["--name", name]));
    }
    args
}

fn case_run_arguments(case: &str, prevouts: Prevouts) -> Vec<String> {
    let mut args = vec!["-m", "sp_interop.cli", "case", "run", case, "--progress-json"];
    if prevouts == Prevouts::Regtest {
        args.extend(["--chain", "regtest"]);
    }
    args.into_iter().map(str::to_string).collect()
}

/// Inserts the global `--allow-dirty` flag right after `-m sp_interop.cli` when asked.
fn with_allow_dirty(mut args: Vec<String>, allow_dirty: bool) -> Vec<String> {
    if allow_dirty && args.len() >= 2 && args[0] == "-m" && args[1] == "sp_interop.cli" {
        args.insert(2, "--allow-dirty".to_owned());
    }
    args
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
    const VECTOR_CHANGES: &str = include_str!("../tests/fixtures/report-vectors-changes.json");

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
    fn judge_panel_text_lists_votes_failures_and_findings() {
        let report = v2_report::parse(include_str!("../tests/fixtures/report-sample.json")).unwrap();
        let case = report.cases.iter().find(|case| !case.findings.is_empty()).unwrap();
        let hop = case.hops.iter().find(|hop| case.findings.iter().any(|f| f.hop == Some(hop.n))).unwrap();
        let text = judge_panel_text(case, hop);
        assert!(hop.votes.iter().all(|vote| text.contains(&format!("{} {}", vote.verdict, vote.judge))));
        assert!(text.contains("no rule") || text.contains("rule"));
    }

    #[test]
    fn allow_dirty_is_a_global_flag_before_the_command() {
        let args = with_allow_dirty(case_run_arguments("c.yaml", Prevouts::Offline), true);
        assert_eq!(&args[..4], ["-m", "sp_interop.cli", "--allow-dirty", "case"]);
        let vectors = vectors_arguments("", "", None, false);
        assert_eq!(with_allow_dirty(vectors.clone(), false), vectors);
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
        assert_eq!(vectors_arguments(" ", "", None, false), ["-m", "sp_interop.cli", "vectors"]);
        assert_eq!(
            vectors_arguments(" bips@2316@pr ", "bips@master@origin", Some(Path::new("artifacts/v2/a/report.json")), true),
            [
                "-m", "sp_interop.cli", "vectors", "--vectors", "bips@2316@pr", "--spec", "bips@master@origin",
                "--baseline", "artifacts/v2/a/report.json", "--judges-only",
            ]
        );
        assert_eq!(providers_arguments(), ["-m", "sp_interop.cli", "providers", "--json", "--hello"]);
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
                "All 4 cases",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Vectors run overflows at {width}: {right_edge}");
        }
    }

    /// A vectors run with a baseline: the changes report selected, the baseline run beside it.
    fn vector_changes_state() -> State {
        let after = PathBuf::from("/nonexistent/artifacts/v2/after");
        let before = PathBuf::from("/nonexistent/artifacts/v2/before");
        State {
            loaded: true,
            tab: Tab::Runs,
            runs: vec![
                Run { dir: after.clone(), report: Ok(v2_report::parse(VECTOR_CHANGES).unwrap()) },
                Run { dir: before, report: Ok(v2_report::parse(VECTORS).unwrap()) },
            ],
            selected_run: Some(after),
            providers: Some(v2_providers::parse(PROVIDERS)),
            ..Default::default()
        }
    }

    #[test]
    fn vectors_run_with_a_baseline_shows_its_source_spec_warnings_and_changes() {
        let mut state = vector_changes_state();
        for width in [640.0, 900.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "Vectors from bip375-test-generator@lptwtpov (20631653)",
                "Reference judge at bips@master@origin (99e21c81)",
                "Changes against vectors-20261020T210000Z",
                "Open the baseline run",
                "2 → 1",
                "agree → disagree (btclib rejects the label)",
                "disagree → agree",
                "1 vectors errored: ImportError: nope",
                "Added vectors (1)",
                "[invalid] a brand new vector",
                "Removed vectors (1)",
                "[valid] an old vector",
                "Still on the wrong side, unchanged (1)",
                "disagree (finalized and extracted by rust-psbt)",
                "1 vectors have a new PSBT and no status change",
            ] {
                assert!(texts.iter().any(|text| text.contains(expected)), "missing {expected:?} at {width}");
            }
            assert!(texts.iter().any(|text| text.starts_with("Warning: bip375-test-generator@lptwtpov")));
            // A new vector handled correctly is not listed as a change, and errors are collapsed.
            assert!(!texts.iter().any(|text| text.contains("missing → agree")));
            assert!(!texts.iter().any(|text| text.contains("Traceback")));
            assert!(right_edge <= width, "Vectors changes overflow at {width}: {right_edge}");
        }
    }

    #[test]
    fn change_filter_and_baseline_counts() {
        let change = |before: &str, after: &str| v2_report::Change {
            before: before.into(),
            after: after.into(),
            ..Default::default()
        };
        assert!(notable(&change("missing", "disagree")));
        assert!(notable(&change("agree", "n/a")));
        assert!(!notable(&change("missing", "agree")));
        assert!(!notable(&change("agree", "missing")));
        assert_eq!(count_against(6, Some(4)), "4 → 6");
        assert_eq!(count_against(6, Some(6)), "6");
        assert_eq!(count_against(6, None), "6");
    }

    #[test]
    fn new_run_vectors_controls_offer_target_spec_baseline_and_judges_only() {
        let mut state = vector_changes_state();
        state.tab = Tab::NewRun;
        state.mode = Mode::Vectors;
        let (texts, right_edge) = render(&mut state, 640.0);
        for expected in ["Vectors", "Spec", "Compare with", "None", "Judges only (skip the workflow role tier and its devices)"] {
            assert!(texts.iter().any(|text| text == expected), "missing {expected:?}");
        }
        assert!(right_edge <= 640.0, "New run overflows: {right_edge}");
    }

    /// The older vectors run on screen, with the changes run beside it to compare with.
    fn compare_state() -> State {
        let mut state = vector_changes_state();
        state.selected_run = Some(PathBuf::from("/nonexistent/artifacts/v2/before"));
        state
    }

    #[test]
    fn vectors_run_without_a_baseline_offers_a_comparison_and_shows_its_result() {
        let mut state = compare_state();
        let (texts, _) = render(&mut state, 900.0);
        assert!(texts.iter().any(|text| text == "Compare with"));
        assert!(texts.iter().any(|text| text == "Pick a vectors run"));
        assert!(!texts.iter().any(|text| text.starts_with("Changes against")));

        let before = PathBuf::from("/nonexistent/artifacts/v2/after");
        let after = PathBuf::from("/nonexistent/artifacts/v2/before");
        state.vector_diff = Some(VectorDiff { after: after.clone(), before: before.clone(), changes: None });
        let (texts, _) = render(&mut state, 900.0);
        assert!(texts.iter().any(|text| text == "Comparing the two runs."));

        let stdout = r#"{"baseline": "vectors-20261021T090000Z", "items": [
            {"section": "valid", "description": "a valid signed PSBT", "subject": "btclib",
             "before": "disagree", "after": "agree", "reason": ""}],
            "added": [], "removed": [], "persisting": [], "psbt_changed": []}"#;
        state.finish_vector_diff(0, stdout, "");
        for width in [640.0, 900.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in ["Changes against vectors-20261021T090000Z", "Open the baseline run", "disagree → agree"] {
                assert!(texts.iter().any(|text| text.contains(expected)), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Comparison overflows at {width}: {right_edge}");
        }

        state.vector_diff = Some(VectorDiff { after, before, changes: None });
        state.finish_vector_diff(2, "", "sp-interop: x.json is a gate report, not a vectors report\n");
        let (texts, _) = render(&mut state, 900.0);
        assert!(texts.iter().any(|text| text.contains("not a vectors report")));
    }

    #[test]
    fn vectors_diff_arguments_follow_the_documented_cli() {
        assert_eq!(
            vectors_diff_arguments(Path::new("a/report.json"), Path::new("b/report.json")),
            ["-m", "sp_interop.cli", "vectors-diff", "a/report.json", "b/report.json", "--json"]
        );
    }

    const RULES: &str = "rules:\n  - id: caravan-rejects-finalized-psbt\n    class: judge-split\n    provider: \"*\"\n    role: finalize\n    reason: \"x\"\n    status: known\n    title: Caravan misreads a pubkey\n    detail: Signature bytes trip the point check.\n    reference: packages/caravan-psbt\n  - id: never-hit\n    class: judge-split\n    reason: \"y\"\n    status: known\n    title: A rule nothing matches\n    detail: Never seen.\n    reference: none\n";

    /// Two readable runs, newest first, and one unreadable report.
    fn history_state(tab: Tab) -> State {
        let newer = PathBuf::from("/nonexistent/artifacts/v2/newer");
        let older = PathBuf::from("/nonexistent/artifacts/v2/older");
        let broken = PathBuf::from("/nonexistent/artifacts/v2/broken");
        State {
            loaded: true,
            tab,
            runs: vec![
                Run { dir: newer, report: Ok(v2_report::parse(OVERVIEW).unwrap()) },
                Run { dir: older, report: Ok(v2_report::parse(VECTORS).unwrap()) },
                Run { dir: broken, report: Err("expected value at line 1".into()) },
            ],
            rules: Some(v2_rules::parse(RULES)),
            providers: Some(v2_providers::parse(PROVIDERS)),
            ..Default::default()
        }
    }

    #[test]
    fn opening_runs_selects_the_newest_run() {
        let mut state = history_state(Tab::Runs);
        state.selected_run = Some(PathBuf::from("/nonexistent/artifacts/v2/older"));
        state.select_newest();
        assert_eq!(state.selected_run, Some(PathBuf::from("/nonexistent/artifacts/v2/newer")));
        let (texts, right_edge) = render(&mut state, 900.0);
        assert!(texts.iter().any(|text| text == "20261021T090000Z-0v3rv1"));
        assert!(!texts.iter().any(|text| text.starts_with("vectors-")));
        assert!(right_edge <= 900.0, "Runs overflows: {right_edge}");
    }

    #[test]
    fn run_picker_shows_the_run_summary_and_lists_the_ten_newest() {
        let mut state = history_state(Tab::Runs);
        let (texts, right_edge) = render(&mut state, 1280.0);
        assert!(texts.iter().any(|text| text == "Random fuzz · 3 cases · 2026-10-21 09:00"), "{texts:#?}");
        assert!(right_edge <= 1280.0, "Runs overflows: {right_edge}");
        let many: Vec<Run> = (0..12)
            .map(|index| Run {
                dir: PathBuf::from(format!("/nonexistent/artifacts/v2/run-{index:02}")),
                report: Ok(v2_report::parse(OVERVIEW).unwrap()),
            })
            .collect();
        let listed = v2_overview::picker_runs(&many);
        assert_eq!(listed.len(), 10);
        assert_eq!(listed[0].dir, many[0].dir);
        assert_eq!(listed[9].dir, many[9].dir);
    }

    #[test]
    fn history_lists_every_run_with_filters_and_collapses_unreadable_reports() {
        let mut state = history_state(Tab::History);
        for width in [900.0, 1280.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in ["2 of 3 runs", "20261021T090000Z-0v3rv1", "vectors-20261020T210000Z", "Unreadable reports (1)"] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "History overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn history_row_opens_the_run_in_runs() {
        let mut state = history_state(Tab::History);
        let target = PathBuf::from("/nonexistent/artifacts/v2/older");
        state.apply(Picks { run: Some(target.clone()), tab: Some(Tab::Runs), ..Picks::default() }, Path::new("/nonexistent"));
        assert_eq!(state.tab, Tab::Runs);
        assert_eq!(state.selected_run, Some(target));
    }

    #[test]
    fn rules_show_hits_over_recent_runs_and_mark_rules_that_were_not_hit() {
        let mut state = history_state(Tab::Rules);
        for width in [900.0, 1280.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "Caravan misreads a pubkey",
                "Matches provider any, role finalize, class judge-split",
                "Not hit in last 2 runs",
                "A rule nothing matches",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Rules overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn rule_hit_opens_the_run_with_its_cause_expanded() {
        let mut state = history_state(Tab::Rules);
        let target = PathBuf::from("/nonexistent/artifacts/v2/newer");
        state.apply(
            Picks {
                run: Some(target.clone()),
                open_cause: Some("caravan-rejects-finalized-psbt".into()),
                tab: Some(Tab::Runs),
                ..Picks::default()
            },
            Path::new("/nonexistent"),
        );
        assert_eq!(state.tab, Tab::Runs);
        assert_eq!(state.selected_run, Some(target));
        assert!(state.open_causes.contains("caravan-rejects-finalized-psbt"));
    }

    #[test]
    fn clicking_a_case_selects_its_first_failing_hop_and_asks_for_a_scroll() {
        let mut state = history_state(Tab::Runs);
        state.selected_run = Some(PathBuf::from("/nonexistent/artifacts/v2/newer"));
        let report = state.runs[0].report.as_ref().unwrap();
        let case = report.cases.iter().find(|case| case.hops.iter().any(needs_attention)).unwrap().id.clone();
        let expected = report.cases.iter().find(|item| item.id == case).and_then(first_failing_hop);
        state.apply(Picks { case: Some(case.clone()), ..Picks::default() }, Path::new("/nonexistent"));
        assert_eq!(state.selected_case.as_deref(), Some(case.as_str()));
        assert_eq!(state.selected_hop, expected);
        assert!(state.scroll_to_detail);
        render(&mut state, 900.0);
        assert!(!state.scroll_to_detail, "the scroll request is consumed by the next frame");
    }

    fn hop(n: u64, verdict: &str) -> Hop {
        Hop { n, votes: vec![v2_report::Vote { judge: "j".into(), verdict: verdict.into(), reason: String::new() }], ..Hop::default() }
    }

    #[test]
    fn first_failing_hop_prefers_a_reject_an_invariant_or_an_error_then_the_first_hop() {
        let case = |hops: Vec<Hop>| Case { hops, ..Case::default() };
        assert_eq!(first_failing_hop(&case(vec![hop(1, "accept"), hop(2, "reject"), hop(3, "accept")])), Some(1));
        let mut broken = hop(2, "accept");
        broken.invariants = v2_report::Invariants { ok: false, failures: vec!["bad".into()] };
        assert_eq!(first_failing_hop(&case(vec![hop(1, "accept"), broken])), Some(1));
        let mut errored = hop(3, "accept");
        errored.status = "error".into();
        assert_eq!(first_failing_hop(&case(vec![hop(1, "accept"), hop(2, "accept"), errored])), Some(2));
        assert_eq!(first_failing_hop(&case(vec![hop(1, "accept"), hop(2, "accept")])), Some(0));
        assert_eq!(first_failing_hop(&case(Vec::new())), None);
    }

    #[test]
    fn delta_arguments_follow_the_documented_cli() {
        assert_eq!(
            delta_arguments("spdk", "baseline/interop.lock"),
            ["-m", "sp_interop.cli", "providers", "--delta", "spdk", "--baseline-lock", "baseline/interop.lock", "--json"]
        );
    }

    #[test]
    fn delta_job_keeps_the_delta_or_the_failure() {
        let mut state = State { loaded: true, tab: Tab::Providers, providers: Some(v2_providers::parse(PROVIDERS)), ..Default::default() };
        state.delta_provider = Some("spdk".into());
        state.finish_delta(0, include_str!("../tests/fixtures/delta-sample.json"), "");
        assert!(matches!(&state.delta, Some(Ok(delta)) if delta.id == "spdk"));
        state.finish_delta(2, "", "sp-interop: unknown provider 'nope'\n");
        assert!(matches!(&state.delta, Some(Err(error)) if error == "unknown provider 'nope'"));
    }

    #[test]
    fn delta_panel_renders_below_the_table_at_both_widths() {
        let mut state = State {
            loaded: true,
            tab: Tab::Providers,
            providers: Some(v2_providers::parse(PROVIDERS)),
            delta_provider: Some("spdk".into()),
            delta: Some(v2_delta::parse(include_str!("../tests/fixtures/delta-sample.json"))),
            ..Default::default()
        };
        for width in [640.0, 1280.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in ["spdk", "Compare with", "Uncommitted files (3)", "Changed since the build (2)",
                "Against baseline", "Open in Regression checks", "Cargo.toml", "+4 -1", "binary"] {
                assert!(texts.iter().any(|text| text.contains(expected)), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "delta panel overflows {width}: {right_edge}");
        }
    }

    #[test]
    fn providers_and_new_run_render_their_controls() {
        let mut state = State { loaded: true, tab: Tab::Providers, providers: Some(v2_providers::parse(PROVIDERS)), ..Default::default() };
        let (texts, right_edge) = render(&mut state, 640.0);
        for expected in ["Level 0", "Conformance", "Level 3", "not installed: checkout coldcard is not present", "btclib",
            "Source", "uncommitted changes", "stale: rebuild", "runs spdk@local:v0.3.1 rust-psbt@5f6e7d8c"] {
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

    const FUZZ: &str = include_str!("../tests/fixtures/report-fuzz.json");

    fn fuzz_state(tab: Tab, case: &str) -> State {
        let report = v2_report::parse(FUZZ).unwrap();
        let dir = PathBuf::from("/nonexistent/artifacts/v2/fuzz");
        State {
            loaded: true,
            tab,
            runs: vec![Run { dir: dir.clone(), report: Ok(report) }],
            selected_run: Some(dir),
            selected_case: Some(case.into()),
            providers: Some(v2_providers::parse(PROVIDERS)),
            ..Default::default()
        }
    }

    #[test]
    fn fuzz_arguments_follow_the_documented_cli() {
        assert_eq!(
            fuzz_arguments("1234", "10m", "", 0.25, Prevouts::Offline),
            ["-m", "sp_interop.cli", "fuzz", "--seed", "1234", "--budget", "10m", "--regtest-sample", "0.25", "--progress-json"]
        );
        // A regtest chain runs every case there, so the sample is not sent with it.
        assert_eq!(
            fuzz_arguments(" 7 ", "90s", " 5 ", 0.9, Prevouts::Regtest),
            ["-m", "sp_interop.cli", "fuzz", "--seed", "7", "--budget", "90s", "--chain", "regtest", "--max-cases", "5", "--progress-json"]
        );
    }

    #[test]
    fn fuzz_needs_a_seed_a_budget_and_a_whole_case_limit() {
        let mut state = State { fuzz_seed: "42".into(), fuzz_budget: "10m".into(), ..Default::default() };
        assert!(fuzz_ready(&state));
        state.fuzz_max_cases = "3x".into();
        assert!(!fuzz_ready(&state));
        state.fuzz_max_cases = String::new();
        state.fuzz_seed = "-1".into();
        assert!(!fuzz_ready(&state));
        state.fuzz_seed = "42".into();
        state.fuzz_budget = " ".into();
        assert!(!fuzz_ready(&state));
    }

    #[test]
    fn replay_arguments_use_the_recorded_backend_or_regtest() {
        let report = Path::new("artifacts/v2/run-1/report.json");
        assert_eq!(
            replay_arguments(report, "fuzz-1234-0002", false),
            ["-m", "sp_interop.cli", "replay", "artifacts/v2/run-1/report.json", "fuzz-1234-0002"]
        );
        assert_eq!(
            replay_arguments(report, "fuzz-1234-0002", true),
            ["-m", "sp_interop.cli", "replay", "artifacts/v2/run-1/report.json", "fuzz-1234-0002", "--chain", "regtest"]
        );
    }

    #[test]
    fn promote_arguments_pass_the_name_or_leave_the_case_id_default() {
        let report = Path::new("artifacts/v2/run-1/report.json");
        assert_eq!(
            promote_arguments(report, "fuzz-1234-0002", "pinned-x"),
            ["-m", "sp_interop.cli", "promote", "artifacts/v2/run-1/report.json", "fuzz-1234-0002", "--name", "pinned-x"]
        );
        assert_eq!(
            promote_arguments(report, "fuzz-1234-0002", "  "),
            ["-m", "sp_interop.cli", "promote", "artifacts/v2/run-1/report.json", "fuzz-1234-0002"]
        );
    }

    #[test]
    fn replay_and_promote_messages_read_the_stdout_json() {
        let reproduced = json!({"case": "c1", "status": "finding", "original_status": "finding", "reproduced": true});
        assert_eq!(replay_outcome(&reproduced), "Replay reproduced c1: finding.");
        let drifted = json!({"case": "c1", "status": "clean", "original_status": "finding", "reproduced": false});
        assert_eq!(
            replay_outcome(&drifted),
            "Replay did not reproduce c1. The original was finding, the replay is clean."
        );
        assert_eq!(
            promote_summary(r#"{"case": "c1", "path": "cases/pinned/c1.yaml", "spec": "shrunk"}"#).unwrap(),
            "Promoted c1 from the shrunk spec to cases/pinned/c1.yaml."
        );
        assert!(promote_summary("{}").is_err());
    }

    #[test]
    fn promote_refusal_shows_the_cli_reason_as_the_error() {
        let mut state = State::default();
        state.finish_promote(2, "", "sp-interop: cases/pinned/x.yaml already exists; pick another --name\n");
        assert_eq!(state.error.as_deref(), Some("cases/pinned/x.yaml already exists; pick another --name"));
        assert_eq!(state.message, "Promote was refused (exit 2).");
    }

    #[test]
    fn shrunk_spec_reads_as_indented_key_value_lines() {
        let spec = json!({
            "shape": "1 input, 1 SP output",
            "outputs": [{"kind": "sp", "amount": 1000}],
            "tags": [],
            "meta": {"seed": 3}
        });
        assert_eq!(
            spec_text(&spec),
            "meta:\n  seed: 3\noutputs:\n  - amount: 1000\n    kind: sp\nshape: 1 input, 1 SP output\ntags: []"
        );
    }

    #[test]
    fn fuzz_mode_renders_its_controls_at_both_widths() {
        let mut state = State { loaded: true, tab: Tab::NewRun, mode: Mode::Fuzz, providers: Some(v2_providers::parse(PROVIDERS)), ..Default::default() };
        for width in [640.0, 900.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in ["Fuzz", "Seed", "Random", "Budget", "Max cases", "Regtest sample", "Offline", "Regtest", "Start"] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "New run fuzz mode overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn fuzz_run_list_names_the_mode_and_seed_and_case_detail_shows_the_new_panels() {
        for (case, expected) in [
            ("fuzz-1234-0001", ["Spend", "pruned finalized inputs 0", "BIP-376 spend: valid", "Backend offline"]),
            ("fuzz-1234-0002", ["resolved-early", "Shrunk in 14 attempts. The spec below is the one Promote writes.", "BIP-376 spend: invalid: input 1 signature fails", "Backend regtest"]),
        ] {
            let mut state = fuzz_state(Tab::Runs, case);
            for width in [640.0, 900.0] {
                let (texts, right_edge) = render(&mut state, width);
                assert!(texts.iter().any(|text| text.starts_with("Random fuzz · seed 1234")), "picker lacks the seed at {width}");
                for text in ["Replay", "Replay on regtest", "Promote", "Pinned name", "Hops"] {
                    assert!(texts.iter().any(|shown| shown == text), "missing {text:?} at {width}");
                }
                for text in expected {
                    assert!(texts.iter().any(|shown| shown == text || shown.contains(text)), "missing {text:?} for {case} at {width}");
                }
                assert!(right_edge <= width, "Case detail for {case} overflows at {width}: {right_edge}");
            }
        }
        let mut state = fuzz_state(Tab::Runs, "fuzz-1234-0002");
        let (texts, _) = render(&mut state, 640.0);
        for expected in ["Shrunk case", "Promote shrunk", "  - amount: 1000"] {
            assert!(texts.iter().any(|text| text.contains(expected)), "missing {expected:?}");
        }
    }

    const OVERVIEW: &str = include_str!("../tests/fixtures/report-overview.json");

    /// A state on the Runs tab with one report selected.
    fn overview_state(report: Report) -> State {
        let dir = PathBuf::from("/nonexistent/artifacts/v2/overview");
        State {
            loaded: true,
            tab: Tab::Runs,
            runs: vec![Run { dir: dir.clone(), report: Ok(report) }],
            selected_run: Some(dir),
            ..Default::default()
        }
    }

    #[test]
    fn run_overview_shows_verdict_case_bar_causes_and_grid_at_both_widths() {
        let mut state = overview_state(v2_report::parse(OVERVIEW).unwrap());
        for width in [900.0, 1280.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "20261021T090000Z-0v3rv1",
                "Random fuzz · 3 cases · 2026-10-21 09:00",
                "All 3 cases",
                "Open HTML report",
                "All findings explained",
                "Exit 0. 2 findings come from 2 known root causes.",
                "1 clean",
                "1 known",
                "1 stopped",
                "0 new",
                "2/3 script valid · 2/2 found by receivers · 1 stopped before a transaction · spend, mempool: not in this run",
                "Root causes",
                "caravan rejects finalized psbt",
                "btclib refuses cosigning with sighash default",
                "stops cases",
                "Where findings land",
                "All 3 cases",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Run overview overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn expanded_cause_says_where_its_findings_land_and_lists_its_cases_with_labels() {
        let mut state = overview_state(v2_report::parse(OVERVIEW).unwrap());
        state.open_causes.insert("caravan-rejects-finalized-psbt".into());
        for width in [900.0, 1280.0] {
            let (texts, right_edge) = render(&mut state, width);
            for expected in [
                "At finalize, on btclib (1)",
                "Rule caravan-rejects-finalized-psbt",
                "ov-caravan",
                "Caravan rejects the finalized PSBT that btclib produced",
            ] {
                assert!(texts.iter().any(|text| text == expected), "missing {expected:?} at {width}");
            }
            assert!(right_edge <= width, "Expanded cause overflows at {width}: {right_edge}");
        }
    }

    #[test]
    fn a_new_verdict_warns_and_a_report_without_an_overview_is_computed() {
        let mut report = v2_report::parse(OVERVIEW).unwrap();
        let overview = report.overview.as_mut().unwrap();
        overview.verdict = "new".into();
        overview.causes[0].status = "new".into();
        let mut state = overview_state(report);
        let (texts, _) = render(&mut state, 900.0);
        for expected in ["1 new root causes need a look", "Exit 1. 2 findings come from 2 root causes."] {
            assert!(texts.iter().any(|text| text == expected), "missing {expected:?}");
        }
        assert!(!texts.iter().any(|text| text == "All findings explained"));

        let mut report = v2_report::parse(OVERVIEW).unwrap();
        report.overview = None;
        let mut state = overview_state(report);
        let (texts, right_edge) = render(&mut state, 900.0);
        assert!(texts.iter().any(|text| text == "All findings explained"));
        assert!(texts.iter().any(|text| text == "caravan rejects finalized psbt"));
        assert!(right_edge <= 900.0, "Computed overview overflows: {right_edge}");
    }
}
