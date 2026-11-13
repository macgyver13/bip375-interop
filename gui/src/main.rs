use eframe::egui;
use serde_json::Value;
use std::ffi::OsStr;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver, Sender};
use url::Url;

mod v2;
mod v2_cases;
mod v2_delta;
mod v2_history;
mod v2_overview;
mod v2_providers;
mod v2_report;
mod v2_rules;

const PROFILES: [(&str, &str); 5] = [
    ("BIP-375 baseline", "baseline/interop.yaml"),
    ("BIP-375 + MuSig2 baseline", "baseline-musig2/interop.yaml"),
    ("Live development", "interop.yaml"),
    ("BIP-375 fetched baseline", "baseline/interop.fetched.yaml"),
    (
        "BIP-375 + MuSig2 fetched baseline",
        "baseline-musig2/interop.fetched.yaml",
    ),
];
const SETUP_GUIDE: &str = "docs/runbook.md";
const LIVE_PROFILE: usize = 2;
const COMPARISON_BASELINES: [(&str, &str); 2] = [
    ("BIP-375 baseline", "baseline/interop.lock"),
    ("BIP-375 + MuSig2 baseline", "baseline-musig2/interop.lock"),
];
const PROJECTS: [&str; 8] = [
    "harness",
    "coldcard",
    "jade",
    "seedsigner",
    "bitsaga-seedsigner",
    "caravan",
    "spdk",
    "btclib",
];

#[derive(Clone, Copy, PartialEq)]
enum Action {
    Compare,
    Doctor,
    Fetch,
    Preview,
    Check,
    PinPreview,
    Pin,
    CoordinatorList,
    CoordinatorSetup,
    CoordinatorRun,
}

enum Event {
    Comparison(Result<Value, String>),
    Progress(Value),
    Finished(Action, i32, String, String),
}

#[derive(Default)]
struct CoordinatorWorkflow {
    cases: Vec<Value>,
    selected: Option<usize>,
    setup: Option<Value>,
    summary: Option<Value>,
    stages: Vec<Value>,
    exit_code: Option<i32>,
    error: Option<String>,
}

impl CoordinatorWorkflow {
    fn case(&self) -> Option<&Value> {
        self.selected.and_then(|index| self.cases.get(index))
    }

    fn scenario_path(&self) -> Option<&str> {
        self.case()?.get("path")?.as_str()
    }

    fn ready(&self) -> bool {
        self.scenario_path().is_some()
            && self.setup.as_ref().is_some_and(|setup| {
                setup["ready"] == true && setup["problems"].as_array().is_some_and(Vec::is_empty)
            })
    }

    fn invalidate(&mut self) {
        self.setup = None;
        self.summary = None;
        self.stages.clear();
        self.exit_code = None;
        self.error = None;
    }

    fn select(&mut self, index: usize) {
        if self.selected != Some(index) {
            self.selected = Some(index);
            self.invalidate();
        }
    }

    fn record_stage(&mut self, stage: Value) {
        if let Some(previous) = self
            .stages
            .iter_mut()
            .find(|item| item["name"] == stage["name"])
        {
            *previous = stage;
        } else {
            self.stages.push(stage);
        }
    }
}

struct App {
    root: PathBuf,
    profile: usize,
    project: usize,
    allow_dirty: bool,
    running: Option<Action>,
    receiver: Receiver<Event>,
    sender: Sender<Event>,
    message: String,
    progress: String,
    completed: usize,
    total: usize,
    doctor: Option<Value>,
    selection: Option<Value>,
    report: Option<Value>,
    summary: Option<Value>,
    pin_changes: Option<Value>,
    pin_reviewed: bool,
    comparison_baseline: usize,
    comparison: Option<Value>,
    comparison_error: Option<String>,
    reviewed_checkout: Option<String>,
    coordinator_view: bool,
    coordinator: CoordinatorWorkflow,
    v2_view: bool,
    v2: v2::State,
}

impl App {
    fn new(root: PathBuf) -> Self {
        let (sender, receiver) = mpsc::channel();
        Self {
            root,
            profile: 0,
            project: 0,
            allow_dirty: false,
            running: None,
            receiver,
            sender,
            message: "Choose a profile, inspect the plan, then run a check.".into(),
            progress: String::new(),
            completed: 0,
            total: 0,
            doctor: None,
            selection: None,
            report: None,
            summary: None,
            pin_changes: None,
            pin_reviewed: false,
            comparison_baseline: 0,
            comparison: None,
            comparison_error: None,
            reviewed_checkout: None,
            coordinator_view: false,
            coordinator: CoordinatorWorkflow::default(),
            v2_view: false,
            v2: v2::State::default(),
        }
    }

    fn select_profile(&mut self, profile: usize) {
        self.profile = profile;
        self.coordinator = CoordinatorWorkflow::default();
        self.pin_reviewed = false;
        self.pin_changes = None;
        self.selection = None;
        self.doctor = None;
        self.summary = None;
        self.report = None;
        self.comparison = None;
        self.comparison_error = None;
        self.reviewed_checkout = None;
        if self.coordinator_view {
            self.message.clear();
        }
    }

    fn setup_guide_link(&mut self, ui: &mut egui::Ui) {
        if ui
            .link("Setup prerequisites")
            .on_hover_text(format!("{SETUP_GUIDE}, \"Setting up a baseline\""))
            .clicked()
        {
            if let Err(error) = open_setup_guide(&self.root) {
                self.message = format!("Could not open {SETUP_GUIDE}: {error}");
            }
        }
    }

    fn start(&mut self, action: Action) {
        if self.running.is_some() {
            return;
        }
        if action == Action::CoordinatorRun && !self.coordinator.ready() {
            return;
        }
        let scenario = self.coordinator.scenario_path().map(str::to_owned);
        if matches!(action, Action::CoordinatorSetup | Action::CoordinatorRun) && scenario.is_none() {
            return;
        }
        self.running = Some(action);
        match action {
            Action::Compare => self.comparison_error = None,
            Action::Doctor => self.doctor = None,
            Action::Fetch => {}
            Action::Preview => self.selection = None,
            Action::Check => {
                self.summary = None;
                self.report = None;
            }
            Action::PinPreview => {
                self.pin_reviewed = false;
                self.pin_changes = None;
            }
            Action::Pin => {}
            Action::CoordinatorList => self.coordinator = CoordinatorWorkflow::default(),
            Action::CoordinatorSetup => {
                self.coordinator.setup = None;
                self.coordinator.error = None;
            }
            Action::CoordinatorRun => {
                self.coordinator.summary = None;
                self.coordinator.stages.clear();
                self.coordinator.exit_code = None;
                self.coordinator.error = None;
            }
        }
        self.message.clear();
        self.progress.clear();
        self.completed = 0;
        self.total = 0;
        let root = self.root.clone();
        let config = PROFILES[self.profile].1.to_string();
        let project = PROJECTS[self.project].to_string();
        let allow_dirty = self.allow_dirty;
        let baseline_lock = (self.profile == LIVE_PROFILE)
            .then(|| COMPARISON_BASELINES[self.comparison_baseline].1.to_string());
        let sender = self.sender.clone();
        std::thread::spawn(move || {
            if action == Action::Doctor && baseline_lock.is_some() {
                let comparison = run_cli(
                    &root, &config, &project, allow_dirty, Action::Compare,
                    baseline_lock.as_deref(), None, sender.clone(),
                ).and_then(|(code, stdout, stderr)| {
                    if code == 0 {
                        serde_json::from_str(&stdout).map_err(|error| error.to_string())
                    } else {
                        Err(stderr.trim().trim_start_matches("error: ").to_string())
                    }
                });
                let _ = sender.send(Event::Comparison(comparison));
            }
            let result = run_cli(
                &root,
                &config,
                &project,
                allow_dirty,
                action,
                baseline_lock.as_deref(),
                scenario.as_deref(),
                sender.clone(),
            );
            let (code, stdout, stderr) = match result {
                Ok(value) => value,
                Err(error) => (2, String::new(), error),
            };
            let _ = sender.send(Event::Finished(action, code, stdout, stderr));
        });
    }

    fn receive(&mut self) {
        while let Ok(event) = self.receiver.try_recv() {
            match event {
                Event::Comparison(result) => match result {
                    Ok(comparison) => self.set_comparison(comparison),
                    Err(error) => {
                        self.comparison = None;
                        self.comparison_error = Some(error);
                    }
                },
                Event::Progress(value) => {
                    if value["event"] == "coordinator-stage" {
                        if self.running == Some(Action::CoordinatorRun) {
                            self.coordinator.record_stage(serde_json::json!({
                                "name": value["stage"], "status": value["status"], "reason": value["reason"],
                            }));
                        }
                        continue;
                    }
                    let stage = value["stage"].as_str().unwrap_or("");
                    if stage == "baseline-comparison" {
                        if let Some(comparison) = value.get("comparison") {
                            self.set_comparison(comparison.clone());
                        }
                        continue;
                    }
                    let name = value["scenario"]
                        .as_str()
                        .or_else(|| value["architecture"].as_str())
                        .unwrap_or("");
                    if let Some(total) = value["total"].as_u64() {
                        self.total = total as usize;
                    }
                    if stage == "case-done" {
                        self.completed = value["index"].as_u64().unwrap_or(0) as usize;
                    } else if stage == "musig2-start" {
                        // One start event per regtest leg, each finished by one musig2-done.
                        self.total += 1;
                    } else if stage == "musig2-done" {
                        self.completed += 1;
                    }
                    self.progress = match stage {
                        "preflight" => "Checking prerequisites and pinned revisions…".into(),
                        "case-start" => format!("Running {name}"),
                        "case-done" => format!(
                            "Finished {name}: {}",
                            value["status"].as_str().unwrap_or("unknown")
                        ),
                        "musig2-start" => format!("Running MuSig2 regtest: {name}"),
                        "musig2-done" => format!(
                            "MuSig2 regtest {name}: {}",
                            if value["passed"] == true {
                                "PASS"
                            } else {
                                "ISSUE"
                            }
                        ),
                        _ => stage.to_string(),
                    };
                }
                Event::Finished(action, code, stdout, stderr) => {
                    self.running = None;
                    self.finish(action, code, &stdout, &stderr);
                }
            }
        }
    }

    fn finish(&mut self, action: Action, code: i32, stdout: &str, stderr: &str) {
        let parsed = serde_json::from_str::<Value>(stdout).ok();
        if matches!(action, Action::CoordinatorList | Action::CoordinatorSetup | Action::CoordinatorRun) {
            self.finish_coordinator(action, code, parsed, stdout, stderr);
            return;
        }
        if parsed.is_none() || (code != 0 && action != Action::Check) {
            self.message = format!(
                "Could not complete: {}",
                if stderr.trim().is_empty() {
                    stdout.trim()
                } else {
                    stderr.trim().trim_start_matches("error: ")
                }
            );
            if action == Action::Compare {
                self.comparison = None;
                self.comparison_error = Some(self.message.clone());
            }
            return;
        }
        if let Some(comparison) = parsed.as_ref().and_then(|value| value.get("baseline_comparison")) {
            self.set_comparison(comparison.clone());
        }
        match action {
            Action::Compare => {
                self.set_comparison(parsed.unwrap());
                self.message = "Review live checkout differences from the selected baseline.".into();
            }
            Action::Doctor => {
                self.doctor = parsed;
                self.message = "Checkout versions and cleanliness are shown below.".into();
            }
            Action::Fetch => {
                self.message = "Pinned checkouts fetched into this profile's paths. Build their prerequisites, then check setup.".into();
            }
            Action::Preview => {
                self.selection = parsed;
                self.message = "Review the selected cases and blocked items before running.".into();
            }
            Action::Check => {
                self.selection = None;
                self.summary = parsed;
                self.report = self
                    .summary
                    .as_ref()
                    .and_then(|v| v["manifest"].as_str())
                    .and_then(|path| std::fs::read_to_string(path).ok())
                    .and_then(|text| serde_json::from_str(&text).ok());
                self.message = if code == 0 {
                    "Check finished. Review coverage and findings below.".into()
                } else {
                    format!(
                        "Check found an issue (exit {code}). Review the cases and reasons below."
                    )
                };
            }
            Action::PinPreview => {
                self.pin_changes = parsed;
                self.pin_reviewed = self.pin_changes.is_some();
                self.message = "Review these proposed revisions before updating the lock.".into();
            }
            Action::CoordinatorList | Action::CoordinatorSetup | Action::CoordinatorRun => unreachable!(),
            Action::Pin => {
                self.pin_reviewed = false;
                self.pin_changes = None;
                self.message = "Pins updated. Run the full check, review changed results, then update expectations together with the lock.".into();
            }
        }
    }

    fn finish_coordinator(&mut self, action: Action, code: i32, parsed: Option<Value>, stdout: &str, stderr: &str) {
        if action == Action::CoordinatorSetup {
            if let Some(mut setup) = parsed {
                if code != 0 { setup["ready"] = Value::Bool(false); }
                self.coordinator.setup = Some(setup);
                self.message = if self.coordinator.ready() {
                    "Coordinator prerequisites passed. The full roundtrip is ready to run.".into()
                } else {
                    "Coordinator setup is blocked. Review the problems below.".into()
                };
                return;
            }
        } else if action == Action::CoordinatorRun {
            self.coordinator.exit_code = Some(code);
            if let Some(summary) = parsed {
                for stage in summary["stages"].as_array().into_iter().flatten() {
                    self.coordinator.record_stage(stage.clone());
                }
                self.coordinator.error = summary["error"].as_str().map(str::to_owned);
                if code != 0 && self.coordinator.error.is_none() && !stderr.trim().is_empty() {
                    self.coordinator.error = Some(stderr.trim().trim_start_matches("error: ").into());
                }
                self.message = if code == 0 {
                    "Coordinator roundtrip finished. Review the evidence scope and artifacts below.".into()
                } else if summary["status"] == "completed" && coordinator_release(PROFILES[self.profile].1) {
                    "Roundtrip completed; the full release gate was not satisfied.".into()
                } else {
                    "Coordinator roundtrip failed. Review the recorded stages and artifacts below.".into()
                };
                self.coordinator.summary = Some(summary);
                return;
            }
        } else if code == 0 {
            if let Some(cases) = parsed.as_ref().and_then(|value| value["cases"].as_array()) {
                self.coordinator.cases = cases.clone();
                self.coordinator.selected = (!cases.is_empty()).then_some(0);
                self.message = if cases.is_empty() {
                    "No coordinator scenarios are available in this profile.".into()
                } else {
                    "Choose a coordinator case and check its prerequisites.".into()
                };
                return;
            }
        }
        let detail = if stderr.trim().is_empty() { stdout.trim() } else { stderr.trim().trim_start_matches("error: ") };
        let error = format!("Could not complete coordinator workflow (exit {code}): {detail}");
        self.message = error.clone();
        self.coordinator.error = Some(error);
    }

    fn coordinator_ui(&mut self, ui: &mut egui::Ui, missing_profile: bool) {
        ui.heading("Coordinator PSBT roundtrip");
        ui.label("Create from the scenario, complete signer rounds, resolve outputs, finalize and extract, then run the independent validators.");
        let idle = self.running.is_none() && !missing_profile;
        ui.add_enabled_ui(idle, |ui| {
            if ui.button("1. List coordinator cases").clicked() {
                self.start(Action::CoordinatorList);
            }
            let mut selected = self.coordinator.selected;
            egui::ComboBox::from_id_salt("coordinator-case")
                .selected_text(self.coordinator.case().and_then(|case| case["scenario"].as_str()).unwrap_or("List cases first"))
                .show_ui(ui, |ui| {
                    for (index, case) in self.coordinator.cases.iter().enumerate() {
                        ui.selectable_value(&mut selected, Some(index), case["scenario"].as_str().unwrap_or("?"));
                    }
                });
            if let Some(index) = selected {
                if self.coordinator.selected != Some(index) {
                    self.message.clear();
                    self.coordinator.select(index);
                }
            }
        });
        if let Some(case) = self.coordinator.case() {
            ui.label(format!("Coordinator: {}   Extractor: {}", case["coordinator"].as_str().unwrap_or("?"), case["extractor"].as_str().unwrap_or("?")));
            let validators: Vec<_> = case["validators"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
            ui.label(format!("Independent validators: {}", validators.join(", ")));
            ui.small(case["path"].as_str().unwrap_or(""));
        }
        ui.horizontal_wrapped(|ui| {
            if ui.add_enabled(idle && self.coordinator.scenario_path().is_some(), egui::Button::new("2. Check coordinator setup")).clicked() {
                self.start(Action::CoordinatorSetup);
            }
            if ui.add_enabled(idle && self.coordinator.ready(), egui::Button::new("3. Run full roundtrip")).clicked() {
                self.start(Action::CoordinatorRun);
            }
            self.setup_guide_link(ui);
        });
        ui.small(if coordinator_release(PROFILES[self.profile].1) {
            "Runs as a release (run-coordinator --release): checks this profile's interop.lock, runs Interop Lab on the BIP-375 snapshots, and requires evidence scope."
        } else {
            "Development run (no --release): the roundtrip and independent validators run, without Interop Lab or the release gate. Pick a baseline profile for a release run."
        });
        if let Some(setup) = &self.coordinator.setup {
            ui.label(if self.coordinator.ready() { "Setup: ready" } else { "Setup: blocked" });
            ui.label(format!("Checked coordinator: {}   Extractor: {}", setup["coordinator"].as_str().unwrap_or("?"), setup["extractor"].as_str().unwrap_or("?")));
            for problem in setup["problems"].as_array().into_iter().flatten().filter_map(Value::as_str) {
                ui.colored_label(egui::Color32::YELLOW, problem);
            }
        }
        if self.running == Some(Action::CoordinatorRun) {
            ui.spinner();
            ui.label("Roundtrip running…");
        }
        ui.label(&self.message);
        egui::ScrollArea::vertical().show(ui, |ui| {
            if let Some(code) = self.coordinator.exit_code {
                let status = self.coordinator.summary.as_ref().and_then(|summary| summary["status"].as_str())
                    .unwrap_or(if code == 0 { "completed" } else { "failed" });
                ui.label(format!("Execution: {status}"));
                if code != 0 {
                    ui.label(if coordinator_release(PROFILES[self.profile].1) {
                        format!("Release gate: not satisfied (exit {code})")
                    } else {
                        format!("Roundtrip failed (exit {code})")
                    });
                }
            }
            if let Some(error) = &self.coordinator.error {
                ui.colored_label(egui::Color32::RED, error);
            }
            if let Some(summary) = &self.coordinator.summary {
                if let Some(stage) = summary["failed_stage"].as_str() {
                    ui.colored_label(egui::Color32::RED, format!("Failed stage: {stage}"));
                }
                ui.label(format!("Coordinator: {}   Extractor: {}", summary["coordinator"].as_str().unwrap_or("?"), summary["extractor"].as_str().unwrap_or("?")));
                ui.strong(format!("Evidence scope: {}", summary["verification_scope"].as_str().unwrap_or("not reported")));
                ui.label(format!("Independent check: {}   Interop Lab: {}", summary["independent_check"].as_str().unwrap_or("not reported"), summary["interop_lab_check"].as_str().unwrap_or("not reported")));
                for (key, label) in [("final_psbt", "Signed PSBT"), ("finalized_psbt", "Finalized PSBT"), ("raw_tx", "Raw transaction"), ("manifest", "Run manifest")] {
                    if let Some(path) = summary[key].as_str() {
                        ui.horizontal_wrapped(|ui| {
                            if ui.link(label).clicked() {
                                let path = Path::new(path);
                                let path = if path.is_absolute() { path.to_path_buf() } else { self.root.join(path) };
                                if let Err(error) = report_url(&path).and_then(|url| webbrowser::open(url.as_str()).map_err(|error| error.to_string())) {
                                    self.coordinator.error = Some(format!("Could not open {label}: {error}"));
                                }
                            }
                            ui.small(path);
                        });
                    }
                }
            }
            for stage in &self.coordinator.stages {
                let text = format!("{}: {}", stage["name"].as_str().unwrap_or("?"), stage["status"].as_str().unwrap_or("?"));
                if stage["status"] == "failed" {
                    ui.colored_label(egui::Color32::RED, text);
                } else {
                    ui.label(text);
                }
                if let Some(reason) = stage["reason"].as_str() {
                    ui.label(reason);
                }
            }
        });
    }

    fn set_comparison(&mut self, comparison: Value) {
        self.comparison = Some(comparison);
        self.comparison_error = None;
    }

    fn checkout_status_ui(&self, ui: &mut egui::Ui) {
        if self.profile == LIVE_PROFILE {
            return;
        }
        if let Some(doctor) = &self.doctor {
            ui.heading("Checkout status");
            if let Some(items) = doctor.as_array() {
                for item in items {
                    ui.label(format!("{}: {}{}", item["name"].as_str().unwrap_or("?"),
                        item["revision"].as_str().unwrap_or("?"),
                        if item["dirty"] == true { " (uncommitted changes)" } else { "" }));
                }
            }
        }
    }

    fn comparison_ui(&mut self, ui: &mut egui::Ui, missing_live_profile: bool) {
        ui.heading("Live checkouts vs. baseline");
        let ready = self.running.is_none() && !missing_live_profile;
        ui.add_enabled_ui(self.running.is_none(), |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label("Compare with");
                egui::ComboBox::from_id_salt("comparison-baseline")
                    .selected_text(COMPARISON_BASELINES[self.comparison_baseline].0)
                    .show_ui(ui, |ui| {
                        for (index, (name, _)) in COMPARISON_BASELINES.iter().enumerate() {
                            if ui.selectable_value(&mut self.comparison_baseline, index, *name).changed() {
                                self.comparison = None;
                                self.comparison_error = None;
                                self.reviewed_checkout = None;
                            }
                        }
                    });
                if ui.add_enabled(ready, egui::Button::new("Compare with baseline")).clicked() {
                    self.start(Action::Compare);
                }
            });
        });
        ui.small("Comparison uses live checkout paths. The run's scenarios and expectations still come from Live development.");
        if let Some(error) = &self.comparison_error {
            ui.colored_label(egui::Color32::YELLOW, error);
        }
        if let Some(comparison) = &self.comparison {
            if let Some(rows) = comparison["checkouts"].as_array() {
                let differing = rows.iter().filter(|row| {
                    row["baseline_revision"].is_string() && row["revision"].is_string()
                        && row["baseline_revision"] != row["revision"]
                }).count();
                let dirty = rows.iter().filter(|row| row["dirty"] == true).count();
                let unpinned = rows.iter().filter(|row| row["status"] == "unpinned").count();
                let unavailable = rows.iter().filter(|row| {
                    row["status"] == "missing" || row["status"] == "error"
                }).count();
                ui.label(format!("{differing} revision differences · {dirty} with uncommitted changes · {unpinned} without a pin · {unavailable} unavailable"));
                if let Some(tested) = self.summary.as_ref().and_then(|value| value.get("baseline_comparison")) {
                    if comparison_state(comparison) != comparison_state(tested) {
                        ui.colored_label(egui::Color32::YELLOW,
                            "This comparison differs from the snapshot recorded for the verification below.");
                    } else {
                        ui.small("This comparison matches the checkout state recorded for the verification below.");
                    }
                }
                egui::Grid::new("baseline-comparison").striped(true).max_col_width(190.0).show(ui, |ui| {
                    ui.strong("Codebase");
                    ui.strong("Locked commit");
                    ui.strong("Live commit");
                    ui.strong("Difference");
                    ui.label("");
                    ui.end_row();
                    for row in rows {
                        let name = row["name"].as_str().unwrap_or("?");
                        ui.label(name);
                        ui.monospace(short_revision(&row["baseline_revision"]))
                            .on_hover_text(row["baseline_revision"].as_str().unwrap_or("No baseline pin"));
                        ui.monospace(short_revision(&row["revision"]))
                            .on_hover_text(row["revision"].as_str().unwrap_or("Unavailable"));
                        ui.label(comparison_status(row));
                        if row["status"] != "matches" || row["dirty"] == true {
                            let selected = self.reviewed_checkout.as_deref() == Some(name);
                            if ui.selectable_label(selected, "Review delta").clicked() {
                                self.reviewed_checkout = (!selected).then(|| name.to_string());
                            }
                        } else {
                            ui.label("");
                        }
                        ui.end_row();
                    }
                });
                if let Some(row) = rows.iter().find(|row| row["name"].as_str() == self.reviewed_checkout.as_deref()) {
                    comparison_detail(ui, row);
                }
            }
            ui.small("Review differences before promoting committed changes into a baseline. Pins cannot capture uncommitted changes.");
        } else if self.comparison_error.is_none() {
            ui.label("Compare with baseline or check setup to inspect live checkout differences.");
        }
        let project = self.comparison.as_ref().and_then(affected_project);
        if ui.add_enabled(ready && project.is_some(), egui::Button::new("Preview affected cases")).clicked() {
            let project = project.unwrap();
            if self.project != project {
                self.project = project;
                self.summary = None;
                self.report = None;
            }
            self.start(Action::Preview);
        }
        if let Some(project) = project {
            ui.small(format!("Affected selection: {}{}", PROJECTS[project], if project == 0 { " (all scenarios)" } else { "" }));
        }
        ui.separator();
    }
}

fn short_revision(value: &Value) -> String {
    value.as_str().map(|revision| revision.chars().take(8).collect())
        .unwrap_or_else(|| "—".into())
}

fn comparison_status(row: &Value) -> String {
    let mut status = match row["status"].as_str().unwrap_or("error") {
        "matches" => "Matches".into(),
        "ahead" => format!("{} ahead", row["ahead"]),
        "behind" => format!("{} behind", row["behind"]),
        "diverged" => format!("Diverged: {} ahead, {} behind", row["ahead"], row["behind"]),
        "revision-differs" => "Revision differs".into(),
        "unpinned" => "No baseline pin".into(),
        "missing" => "Missing checkout".into(),
        _ => "Comparison unavailable".into(),
    };
    if row["dirty"] == true {
        status = if row["status"] == "matches" { "Uncommitted changes".into() }
            else { format!("{status} + uncommitted") };
    }
    status
}

fn comparison_detail(ui: &mut egui::Ui, row: &Value) {
    ui.separator();
    ui.strong(format!("{} · {}", row["name"].as_str().unwrap_or("?"), comparison_status(row)));
    if let Some(path) = row["path"].as_str() { ui.small(path); }
    ui.label(format!("Baseline: {}", row["baseline_revision"].as_str().unwrap_or("No baseline pin")));
    ui.label(format!("Live: {}", row["revision"].as_str().unwrap_or("Unavailable")));
    if let Some(error) = row["error"].as_str() {
        ui.colored_label(egui::Color32::YELLOW, error);
    }
    ui.collapsing("Commit history · live commits absent from baseline", |ui| {
        if let Some(commits) = row["commits"].as_array().filter(|commits| !commits.is_empty()) {
            for commit in commits {
                ui.label(format!("{}  {}", short_revision(&commit["revision"]), commit["subject"].as_str().unwrap_or("")));
            }
            if row["ahead"].as_u64().is_some_and(|count| count > commits.len() as u64) {
                ui.small(format!("Showing the latest {} live commits.", commits.len()));
            }
        } else {
            ui.label("No live-only commits recorded.");
        }
    });
    for (key, title) in [("changed_files", "Changed files · baseline to live commit"),
                         ("uncommitted_files", "Uncommitted files · staged, unstaged, and untracked")] {
        ui.collapsing(title, |ui| {
            if let Some(files) = row[key].as_array().filter(|files| !files.is_empty()) {
                for file in files { ui.monospace(file.as_str().unwrap_or("?")); }
            } else {
                ui.label("No files recorded.");
            }
        });
    }
}

fn affected_project(comparison: &Value) -> Option<usize> {
    let rows = comparison["checkouts"].as_array()?;
    let affected: Vec<_> = rows.iter()
        .filter(|row| row["status"] != "matches" || row["dirty"] == true).collect();
    if affected.is_empty() { return None; }
    if affected.len() == 1 {
        let name = affected[0]["name"].as_str()?;
        return Some(PROJECTS.iter().position(|project| *project == name).unwrap_or(0));
    }
    Some(0)
}

fn comparison_state(comparison: &Value) -> Value {
    let states: Vec<_> = comparison["checkouts"].as_array().into_iter().flatten().map(|row| {
        serde_json::json!({"name": row["name"], "path": row["path"], "revision": row["revision"],
            "dirty": row["dirty"], "diff_sha256": row["diff_sha256"], "status": row["status"]})
    }).collect();
    serde_json::json!({"baseline_lock": comparison["baseline_lock"],
        "lock_sha256": comparison["lock_sha256"], "checkouts": states})
}

fn live_profile_source(root: &Path) -> PathBuf {
    let common_dir = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["rev-parse", "--path-format=absolute", "--git-common-dir"])
        .output()
        .ok()
        .filter(|output| output.status.success())
        .and_then(|output| String::from_utf8(output.stdout).ok())
        .map(|path| PathBuf::from(path.trim()));
    if let Some(source) = common_dir
        .and_then(|path| path.parent().map(|parent| parent.join("interop.yaml")))
        .filter(|path| path.is_file())
    {
        return source;
    }
    root.join("config/interop.example.yaml")
}

fn create_live_profile(root: &Path, source: &Path) -> Result<(), String> {
    let contents = std::fs::read(source)
        .map_err(|error| format!("could not read {}: {error}", source.display()))?;
    let destination = root.join("interop.yaml");
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&destination)
        .map_err(|error| format!("could not create {}: {error}", destination.display()))?;
    file.write_all(&contents)
        .map_err(|error| format!("could not write {}: {error}", destination.display()))
}

/// Errors that mean a checkout is missing, at the wrong commit, or not built yet.
fn needs_setup(message: &str) -> bool {
    ["preflight failed", "missing checkout", ", found "]
        .iter()
        .any(|needle| message.contains(needle))
}

fn open_setup_guide(root: &Path) -> Result<(), String> {
    let path = root.join(SETUP_GUIDE);
    let url = Url::from_file_path(&path)
        .map_err(|()| format!("invalid setup guide path: {}", path.display()))?;
    webbrowser::open(url.as_str()).map_err(|error| error.to_string())
}

fn report_url(path: &Path) -> Result<Url, String> {
    let path = path
        .canonicalize()
        .map_err(|error| format!("could not find HTML report: {error}"))?;
    Url::from_file_path(&path).map_err(|()| format!("invalid HTML report path: {}", path.display()))
}

fn cli_path(
    root: &Path,
    inherited: &OsStr,
    home: Option<&OsStr>,
) -> Result<std::ffi::OsString, String> {
    let mut paths = Vec::new();
    let venv_bin = root.join(".venv/bin");
    if venv_bin.is_dir() {
        paths.push(venv_bin);
    }
    paths.extend(std::env::split_paths(inherited));
    paths.extend([
        PathBuf::from("/opt/homebrew/bin"),
        PathBuf::from("/usr/local/bin"),
    ]);
    if let Some(home) = home {
        paths.push(PathBuf::from(home).join(".local/bin"));
        paths.push(PathBuf::from(home).join(".cargo/bin"));
    }
    paths.dedup();
    std::env::join_paths(paths).map_err(|error| error.to_string())
}

/// Release mode needs the interop.lock that only the pinned profiles have.
fn coordinator_release(config: &str) -> bool {
    config.starts_with("baseline/") || config.starts_with("baseline-musig2/")
}

fn check_mode(config: &str, project: &str) -> &'static str {
    if project == "harness" && config.starts_with("baseline-musig2/") {
        "--release"
    } else {
        "--exhaustive"
    }
}

fn run_cli(
    root: &Path,
    config: &str,
    project: &str,
    allow_dirty: bool,
    action: Action,
    baseline_lock: Option<&str>,
    scenario: Option<&str>,
    sender: Sender<Event>,
) -> Result<(i32, String, String), String> {
    let local_python = root.join(".venv/bin/python");
    let python = if local_python.is_file() {
        local_python
    } else {
        PathBuf::from("python3")
    };
    let mut command = Command::new(python);
    command
        .current_dir(root)
        .env("PYTHONPATH", root.join("src"))
        .env(
            "PATH",
            cli_path(
                root,
                &std::env::var_os("PATH").unwrap_or_default(),
                std::env::var_os("HOME").as_deref(),
            )?,
        )
        .args(cli_arguments(config, project, allow_dirty, action, baseline_lock, scenario));
    let mut child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("could not start the CLI: {error}"))?;
    let stderr = child.stderr.take().ok_or("missing CLI stderr")?;
    let progress_sender = sender.clone();
    let stderr_reader = std::thread::spawn(move || {
        let mut problems = String::new();
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            if let Ok(event) = serde_json::from_str::<Value>(&line) {
                if event.get("stage").is_some() {
                    let _ = progress_sender.send(Event::Progress(event));
                    continue;
                }
            }
            problems.push_str(&line);
            problems.push('\n');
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

fn cli_arguments(config: &str, project: &str, allow_dirty: bool, action: Action,
                 baseline_lock: Option<&str>, scenario: Option<&str>) -> Vec<String> {
    let mut args = vec!["-m", "bip375_interop.cli", "--config", config];
    if allow_dirty && !matches!(action, Action::PinPreview | Action::Pin | Action::Compare) {
        args.push("--allow-dirty");
    }
    match action {
        Action::Compare => args.extend(["compare", "--baseline-lock", baseline_lock.unwrap()]),
        Action::Doctor => args.push("doctor"),
        Action::Fetch => args.extend(["fetch", "--in-place"]),
        Action::Preview | Action::Check => {
            args.extend(["check", "--project", project,
                if action == Action::Preview { "--dry-run" } else { "--progress-json" },
                check_mode(config, project)]);
            if let Some(lock) = baseline_lock { args.extend(["--baseline-lock", lock]); }
        }
        Action::PinPreview => args.extend(["pin", "--dry-run"]),
        Action::Pin => args.push("pin"),
        Action::CoordinatorList => args.push("coordinator-list"),
        Action::CoordinatorSetup => args.extend(["coordinator-setup", scenario.unwrap()]),
        Action::CoordinatorRun => {
            args.extend(["run-coordinator", scenario.unwrap(), "--progress-json"]);
            if coordinator_release(config) { args.push("--release"); }
        }
    }
    args.into_iter().map(str::to_string).collect()
}

impl eframe::App for App {
    fn save(&mut self, storage: &mut dyn eframe::Storage) {
        self.v2.save(storage);
    }

    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        self.receive();
        if self.running.is_some() {
            ui.ctx()
                .request_repaint_after(std::time::Duration::from_millis(100));
        }
        egui::CentralPanel::default().show(ui, |ui| {
            ui.heading("BIP-375 interoperability");
            // One job at a time across all views: runs share the simulators, QEMU and regtest.
            let busy = self.running.is_some() || self.v2.busy();
            ui.add_enabled_ui(!busy, |ui| {
                ui.horizontal(|ui| {
                    if ui.selectable_label(!self.coordinator_view && !self.v2_view, "Regression checks").clicked() {
                        self.coordinator_view = false;
                        self.v2_view = false;
                    }
                    if ui.selectable_label(self.coordinator_view, "Coordinator roundtrip").clicked() {
                        self.coordinator_view = true;
                        self.v2_view = false;
                    }
                    if ui.selectable_label(self.v2_view, "Provider runs").clicked() {
                        self.v2_view = true;
                        self.coordinator_view = false;
                    }
                }).response.on_disabled_hover_text("A run is in progress. Wait for it to finish before switching views.");
            });
            ui.label(if self.v2_view { "Run providers role by role against each other and the BIP-375 vectors, and explain each disagreement. Uses the checkouts in interop.yaml." } else if self.coordinator_view { "Choose a coordinator case and verify its full PSBT roundtrip." } else { "Choose what changed, review coverage, and see why a case needs attention." });
            ui.separator();
            if self.v2_view {
                if v2::show(ui, &mut self.v2, &self.root) && !self.v2.busy() {
                    self.v2_view = false;
                    self.select_profile(LIVE_PROFILE);
                }
                return;
            }
            ui.add_enabled_ui(self.running.is_none(), |ui| {
            ui.horizontal(|ui| {
                ui.label("Profile");
                egui::ComboBox::from_id_salt("profile")
                    .selected_text(PROFILES[self.profile].0)
                    .show_ui(ui, |ui| {
                        for (index, (name, _)) in PROFILES.iter().enumerate() {
                            if ui.selectable_value(&mut self.profile, index, *name).changed() {
                                self.select_profile(index);
                            }
                        }
                    });
                if !self.coordinator_view {
                    ui.label("Changed code");
                    egui::ComboBox::from_id_salt("project")
                        .selected_text(PROJECTS[self.project])
                        .show_ui(ui, |ui| {
                            for (index, name) in PROJECTS.iter().enumerate() {
                                if ui.selectable_value(&mut self.project, index, *name).changed() {
                                    self.selection = None;
                                    self.summary = None;
                                    self.report = None;
                                }
                            }
                        });
                }
            });
            if ui.checkbox(&mut self.allow_dirty, "Include uncommitted checkout changes (result is not reproducible)").changed() {
                self.coordinator.invalidate();
                if self.coordinator_view { self.message.clear(); }
            }
            });
            if !self.coordinator_view {
                ui.label(if check_mode(PROFILES[self.profile].1, PROJECTS[self.project]) == "--release" {
                    "Full release gate (check --release): BIP-375/BIP-376 with Caravan, SPDK, btclib and Interop Lab, then both MuSig2 regtest legs."
                } else {
                    "All validators (check --exhaustive): matching scenarios with the independent validators, without Interop Lab or the MuSig2 legs. For the full release gate, pick the MuSig2 baseline with Changed code = harness."
                });
            }
            let missing_live_profile = self.profile == LIVE_PROFILE && !self.root.join("interop.yaml").is_file();
            if missing_live_profile {
                let source = live_profile_source(&self.root);
                ui.colored_label(egui::Color32::YELLOW, "Live development needs a local interop.yaml in this checkout.");
                ui.label(format!("Create it from {} and review the checkout paths before running.", source.display()));
                if ui.button("Create live profile").clicked() {
                    self.message = match create_live_profile(&self.root, &source) {
                        Ok(()) => format!("Created interop.yaml from {}. Review its paths, then check setup.", source.display()),
                        Err(error) => format!("Could not create live profile: {error}"),
                    };
                }
            }
            if self.coordinator_view {
                self.coordinator_ui(ui, missing_live_profile);
                return;
            }
            ui.horizontal(|ui| {
                let ready = self.running.is_none() && !missing_live_profile;
                if ui.add_enabled(ready, egui::Button::new("1. Check setup")).clicked() { self.start(Action::Doctor); }
                if ui.add_enabled(ready && self.profile < 2, egui::Button::new("Fetch pinned sources")).clicked() { self.start(Action::Fetch); }
                if ui.add_enabled(ready, egui::Button::new("2. Preview cases")).clicked() { self.start(Action::Preview); }
                if ui.add_enabled(ready, egui::Button::new("3. Verify now")).clicked() { self.start(Action::Check); }
                self.setup_guide_link(ui);
            });
            if self.running.is_some() {
                ui.add(egui::ProgressBar::new(if self.total == 0 { 0.0 } else { self.completed as f32 / self.total as f32 })
                    .show_percentage());
                ui.label(&self.progress);
            }
            ui.label(&self.message);
            if needs_setup(&self.message) {
                ui.horizontal(|ui| {
                    ui.label("Missing or unbuilt checkouts:");
                    self.setup_guide_link(ui);
                });
            }
            ui.separator();
            egui::ScrollArea::vertical().show(ui, |ui| {
                if self.profile == LIVE_PROFILE {
                    self.comparison_ui(ui, missing_live_profile);
                }
                if let Some(selection) = &self.selection {
                    ui.heading("Planned cases");
                    if let Some(cases) = selection["cases"].as_array() {
                        ui.label(format!("{} selected; blocked cases need a prepared PSBT or implementation.", cases.len()));
                        for case in cases {
                            let status = case["status"].as_str().unwrap_or("?");
                            let name = case["scenario"].as_str().unwrap_or("?");
                            ui.collapsing(format!("{status}: {name}"), |ui| {
                                if let Some(reason) = case["reason"].as_str() { ui.label(reason); }
                                if let Some(psbt) = case["psbt"].as_str() { ui.label(format!("PSBT: {psbt}")); }
                            });
                        }
                    }
                }
                self.checkout_status_ui(ui);
                if let Some(summary) = &self.summary {
                    ui.heading("Verification report");
                    if let Some(tested) = summary.get("baseline_comparison") {
                        ui.collapsing("Baseline comparison recorded for this verification", |ui| {
                            ui.small(tested["baseline_lock"].as_str().unwrap_or(""));
                            if let Some(rows) = tested["checkouts"].as_array() {
                                for row in rows {
                                    ui.label(format!("{}: {} → {} · {}", row["name"].as_str().unwrap_or("?"),
                                        short_revision(&row["baseline_revision"]), short_revision(&row["revision"]), comparison_status(row)));
                                }
                            }
                            ui.small("The full snapshot is saved in this verification's JSON manifest.");
                        });
                    }
                    let counts = &summary["counts"];
                    let failing_labels = ["REGRESSION", "UNCLASSIFIED", "NEW"];
                    let has_issue = failing_labels.iter().any(|label| summary["labels"][*label].as_u64().unwrap_or(0) > 0)
                        || summary["musig2_legs"].as_array().is_some_and(|legs| legs.iter().any(|leg| leg["passed"] != true));
                    if has_issue {
                        ui.colored_label(egui::Color32::RED, "Action needed: review the cases and MuSig2 legs below.");
                    }
                    let expected = &summary["expected"];
                    ui.label(format!("Passed: {}   Failed: {} ({} expected)   Blocked: {} ({} expected)   Completed without full evidence: {}",
                        counts["passed"], counts["failed"], expected["failed"].as_u64().unwrap_or(0),
                        counts["blocked"], expected["blocked"].as_u64().unwrap_or(0), counts["completed"]));
                    let lab_skipped = self.report.as_ref().and_then(|report| report["results"].as_array())
                        .map_or(0, |results| results.iter().filter(|case| case["reason"] == "interop-lab-skipped").count());
                    if lab_skipped > 0 {
                        ui.label(format!("{lab_skipped} completed cases passed Caravan, SPDK and btclib; only Interop Lab is missing, which the release check runs."));
                    }
                    if let Some(results) = self.report.as_ref().and_then(|report| report["results"].as_array()) {
                        for (prefix, title) in [("bip375-", "BIP-375"), ("bip376-", "BIP-376"), ("musig2-sp-", "MuSig2 + Silent Payments")] {
                            let cases: Vec<_> = results.iter().filter(|case| case["name"].as_str().is_some_and(|name| name.starts_with(prefix))).collect();
                            if !cases.is_empty() {
                                let passed = cases.iter().filter(|case| case["status"] == "passed").count();
                                let failed = cases.iter().filter(|case| case["status"] == "failed").count();
                                let blocked = cases.iter().filter(|case| case["status"] == "blocked").count();
                                let completed = cases.iter().filter(|case| case["status"] == "completed").count();
                                ui.label(format!("{title}: {passed} passed, {failed} failed, {blocked} blocked, {completed} signing rounds completed"));
                            }
                        }
                    }
                    if let Some(legs) = summary["musig2_legs"].as_array() {
                        for leg in legs {
                            ui.collapsing(format!("MuSig2 {}: {}", leg["architecture"].as_str().unwrap_or("?"),
                                if leg["passed"] == true { "PASS" } else { "ISSUE" }), |ui| {
                                ui.label(leg["line"].as_str().or_else(|| leg["reason"].as_str())
                                    .unwrap_or("No detail was recorded."));
                            });
                        }
                    }
                    if let Some(report) = &self.report {
                        if let Some(results) = report["results"].as_array() {
                            for result in results {
                                let name = result["name"].as_str().unwrap_or("?");
                                let status = result["status"].as_str().unwrap_or("?");
                                let label = result["label"].as_str().unwrap_or("");
                                let needs_attention = failing_labels.contains(&label) || status == "failed";
                                let title = egui::RichText::new(format!("{label}  {status}  {name}"))
                                    .color(if needs_attention { egui::Color32::RED } else { ui.visuals().text_color() });
                                egui::CollapsingHeader::new(title).default_open(needs_attention).show(ui, |ui| {
                                    ui.label(result["reason"].as_str().unwrap_or("No further detail recorded."));
                                });
                            }
                        }
                    }
                    if let Some(path) = summary["report"].as_str() {
                        if ui.link("Open full HTML report").clicked() {
                            if let Err(error) = report_url(Path::new(path))
                                .and_then(|url| webbrowser::open(url.as_str()).map_err(|error| error.to_string())) {
                                self.message = format!("Could not open HTML report: {error}");
                            }
                        }
                        ui.small(path);
                    }
                }
                if self.profile != LIVE_PROFILE {
                ui.separator();
                ui.heading("Update a baseline after code changes");
                ui.label("Pins record exact clean checkout revisions. Review the changes, update the lock, rerun verification, then review expectations.yaml together with the lock. Use an original profile to update pins; fetched profiles reproduce existing pins.");
                ui.horizontal(|ui| {
                    let ready = self.running.is_none() && !missing_live_profile;
                    if ui.add_enabled(ready && self.profile < 2, egui::Button::new("Preview pin changes")).clicked() { self.start(Action::PinPreview); }
                    if ui.add_enabled(ready && self.profile < 2 && self.pin_reviewed && self.pin_changes.as_ref().is_some_and(|v| v["changed"].as_object().is_some_and(|c| !c.is_empty())),
                        egui::Button::new("Update pins")).clicked() { self.start(Action::Pin); }
                });
                if let Some(changes) = &self.pin_changes {
                    if let Some(items) = changes["changed"].as_object() {
                        if items.is_empty() { ui.label("All checkout revisions already match the lock."); }
                        for (name, item) in items {
                            ui.label(format!("{name}: {} → {}", item["from"].as_str().unwrap_or("unpinned"),
                                item["to"].as_str().unwrap_or("?")));
                        }
                    }
                }
                }
            });
        });
    }
}

fn main() -> eframe::Result {
    let root = std::env::args()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(".."));
    let root = root.canonicalize().unwrap_or(root);
    eframe::run_native(
        "BIP-375 interoperability",
        eframe::NativeOptions::default(),
        Box::new(move |cc| {
            let mut app = App::new(root);
            app.v2.restore(cc.storage);
            Ok(Box::new(app))
        }),
    )
}

#[cfg(test)]
mod tests {
    use super::{
        affected_project, check_mode, cli_arguments, cli_path, comparison_state, comparison_status,
        create_live_profile, live_profile_source, needs_setup, report_url, Action, App,
        COMPARISON_BASELINES, PROJECTS, SETUP_GUIDE,
    };
    use std::ffi::OsStr;
    use std::path::Path;
    use std::process::Command;
    use serde_json::json;

    fn coordinator_app() -> App {
        let mut app = App::new(std::env::temp_dir());
        app.finish(Action::CoordinatorList, 0, &json!({"cases": [
            {"scenario": "coordinator-a", "path": "scenarios/a.yaml", "coordinator": "spdk", "extractor": "btclib", "validators": ["btclib", "caravan"]},
            {"scenario": "coordinator-b", "path": "scenarios/b.yaml", "coordinator": "caravan", "extractor": "spdk", "validators": ["spdk", "btclib"]}
        ]}).to_string(), "");
        app
    }

    #[test]
    fn coordinator_commands_use_the_selected_scenario_and_release_only_on_baselines() {
        for (config, release) in [("baseline/interop.yaml", true), ("baseline-musig2/interop.yaml", true), ("interop.yaml", false)] {
            let mut run = vec!["run-coordinator", "scenarios/a case.yaml", "--progress-json"];
            if release { run.push("--release"); }
            for (action, tail) in [
                (Action::CoordinatorList, vec!["coordinator-list"]),
                (Action::CoordinatorSetup, vec!["coordinator-setup", "scenarios/a case.yaml"]),
                (Action::CoordinatorRun, run),
            ] {
                let args = cli_arguments(config, "jade", true, action, Some("baseline/interop.lock"), Some("scenarios/a case.yaml"));
                assert_eq!(&args[..5], &["-m", "bip375_interop.cli", "--config", config, "--allow-dirty"]);
                assert_eq!(&args[5..], tail);
                assert!(!args.contains(&"--project".into()));
                assert!(!args.contains(&"--baseline-lock".into()));
            }
        }
        let clean = cli_arguments("interop.yaml", "harness", false, Action::CoordinatorRun, None, Some("scenarios/a.yaml"));
        assert!(!clean.contains(&"--allow-dirty".into()));
    }

    #[test]
    fn coordinator_run_requires_setup_and_selection_changes_invalidate_it() {
        let mut app = coordinator_app();
        assert!(!app.coordinator.ready());
        app.start(Action::CoordinatorRun);
        assert!(app.running.is_none());
        for setup in [json!({"ready": false, "problems": ["missing coordinator"]}),
                      json!({"ready": true, "problems": ["missing extractor"]})] {
            app.finish(Action::CoordinatorSetup, 0, &setup.to_string(), "");
            assert!(!app.coordinator.ready());
        }
        app.finish(Action::CoordinatorSetup, 0, &json!({"ready": true, "problems": []}).to_string(), "");
        assert!(app.coordinator.ready());
        app.coordinator.select(0);
        assert!(app.coordinator.ready());
        app.coordinator.summary = Some(json!({"raw_tx": "old.tx"}));
        app.coordinator.record_stage(json!({"name": "create", "status": "passed"}));
        app.coordinator.select(1);
        assert!(!app.coordinator.ready());
        assert!(app.coordinator.summary.is_none());
        assert!(app.coordinator.stages.is_empty());
        app.finish(Action::CoordinatorSetup, 0, &json!({"ready": true, "problems": []}).to_string(), "");
        app.select_profile(super::LIVE_PROFILE);
        assert!(!app.coordinator.ready());
        assert!(app.coordinator.cases.is_empty());
        assert!(app.coordinator.selected.is_none());
    }

    #[test]
    fn coordinator_failures_keep_stages_and_available_artifacts() {
        let mut app = coordinator_app();
        app.running = Some(Action::CoordinatorRun);
        for event in [
            json!({"event": "coordinator-stage", "stage": "create", "status": "running"}),
            json!({"event": "coordinator-stage", "stage": "create", "status": "passed"}),
            json!({"event": "coordinator-stage", "stage": "validators", "status": "failed", "reason": "btclib rejected PSBT"}),
        ] {
            app.sender.send(super::Event::Progress(event)).unwrap();
        }
        let summary = json!({"status": "failed", "error": "btclib rejected PSBT", "failed_stage": "validators",
            "final_psbt": "signed.psbt", "manifest": "manifest.json", "raw_tx": "raw.tx",
            "finalized_psbt": "finalized.psbt", "coordinator": "caravan", "extractor": "spdk",
            "verification_scope": "interop-only", "stages": [{"name": "create", "status": "passed"}]});
        app.sender.send(super::Event::Finished(Action::CoordinatorRun, 1, summary.to_string(), "error: release gate failed".into())).unwrap();
        app.receive();
        assert!(app.running.is_none());
        assert_eq!(app.coordinator.exit_code, Some(1));
        assert_eq!(app.coordinator.summary, Some(summary));
        assert_eq!(app.coordinator.stages.len(), 2);
        assert_eq!(app.coordinator.stages[0]["status"], "passed");
        assert_eq!(app.coordinator.stages[1]["reason"], "btclib rejected PSBT");
        assert_eq!(app.coordinator.error.as_deref(), Some("btclib rejected PSBT"));
        assert_eq!(app.completed, 0);
    }

    #[test]
    fn coordinator_failure_without_json_retains_streamed_stage_reason() {
        let mut app = coordinator_app();
        app.running = Some(Action::CoordinatorRun);
        app.sender.send(super::Event::Progress(json!({"event": "coordinator-stage", "stage": "resolve", "status": "failed", "reason": "missing shares"}))).unwrap();
        app.sender.send(super::Event::Finished(Action::CoordinatorRun, 2, String::new(), "error: missing shares".into())).unwrap();
        app.receive();
        assert_eq!(app.coordinator.exit_code, Some(2));
        assert!(app.coordinator.summary.is_none());
        assert_eq!(app.coordinator.stages[0]["reason"], "missing shares");
        assert!(app.coordinator.error.as_ref().unwrap().contains("missing shares"));
    }

    #[test]
    fn coordinator_completion_does_not_promote_scope_or_replace_regression_results() {
        let mut app = coordinator_app();
        let regression = json!({"counts": {"passed": 2}});
        app.summary = Some(regression.clone());
        let summary = json!({"verification_scope": "interop-only", "stages": []});
        app.finish(Action::CoordinatorRun, 0, &summary.to_string(), "");
        assert_eq!(app.coordinator.exit_code, Some(0));
        assert_eq!(app.coordinator.summary, Some(summary));
        assert_eq!(app.summary, Some(regression));
        assert!(app.coordinator.error.is_none());
    }

    #[test]
    fn unavailable_coordinator_bridge_and_empty_catalog_leave_run_disabled() {
        let mut app = App::new(std::env::temp_dir());
        app.finish(Action::CoordinatorList, 2, "", "error: invalid choice: coordinator-list");
        assert!(!app.coordinator.ready());
        assert!(app.coordinator.error.as_ref().unwrap().contains("invalid choice"));
        app.coordinator = super::CoordinatorWorkflow::default();
        app.finish(Action::CoordinatorList, 0, r#"{"cases": []}"#, "");
        assert!(app.coordinator.selected.is_none());
        assert!(!app.coordinator.ready());
    }

    #[test]
    fn unsuccessful_setup_preserves_problems_and_cannot_enable_run() {
        let mut app = coordinator_app();
        app.finish(Action::CoordinatorSetup, 1, &json!({"ready": false,
            "problems": ["missing spdk-coordinator"], "coordinator": "spdk", "extractor": "btclib"}).to_string(), "");
        assert!(!app.coordinator.ready());
        assert_eq!(app.coordinator.setup.as_ref().unwrap()["problems"][0], "missing spdk-coordinator");
        assert_eq!(app.coordinator.setup.as_ref().unwrap()["ready"], false);
    }

    #[cfg(unix)]
    #[test]
    fn coordinator_bridge_streams_events_and_retains_nonzero_json_response() {
        use std::os::unix::fs::PermissionsExt;
        let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
        let root = std::env::temp_dir().join(format!("bip375-coordinator-bridge-{}-{stamp}", std::process::id()));
        std::fs::create_dir_all(root.join(".venv/bin")).unwrap();
        let python = root.join(".venv/bin/python");
        std::fs::write(&python, r#"#!/bin/sh
printf '%s\n' '{"event":"coordinator-stage","stage":"resolve","status":"failed","reason":"missing shares"}' >&2
printf '%s\n' 'error: missing shares' >&2
printf '%s\n' '{"manifest":"failed-manifest.json","verification_scope":"interop-only","stages":[{"name":"resolve","status":"failed","reason":"missing shares"}]}'
exit 1
"#).unwrap();
        std::fs::set_permissions(&python, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut app = App::new(root.clone());
        app.running = Some(Action::CoordinatorRun);
        let (code, stdout, stderr) = super::run_cli(&root, "interop.yaml", "harness", false,
            Action::CoordinatorRun, None, Some("scenarios/a.yaml"), app.sender.clone()).unwrap();
        assert_eq!(code, 1);
        assert_eq!(stderr.trim(), "error: missing shares");
        app.sender.send(super::Event::Finished(Action::CoordinatorRun, code, stdout, stderr)).unwrap();
        app.receive();
        assert_eq!(app.coordinator.stages[0]["reason"], "missing shares");
        assert_eq!(app.coordinator.summary.as_ref().unwrap()["manifest"], "failed-manifest.json");
        assert_eq!(app.coordinator.exit_code, Some(1));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn coordinator_view_renders_scope_failure_and_artifacts_at_desktop_widths() {
        fn text(shape: &eframe::egui::epaint::Shape, texts: &mut Vec<String>) {
            match shape {
                eframe::egui::epaint::Shape::Text(item) => texts.push(item.galley.text().to_owned()),
                eframe::egui::epaint::Shape::Vec(shapes) => {
                    for shape in shapes { text(shape, texts); }
                }
                _ => {}
            }
        }
        let mut app = coordinator_app();
        app.finish(Action::CoordinatorRun, 1, &json!({"status": "failed", "error": "validator rejected PSBT",
            "failed_stage": "validators", "verification_scope": "interop-only",
            "coordinator": "caravan", "extractor": "spdk", "final_psbt": "signed.psbt", "finalized_psbt": "finalized.psbt",
            "raw_tx": "raw.tx", "manifest": "manifest.json", "independent_check": "ran", "interop_lab_check": "failed",
            "stages": [{"name": "validators", "status": "failed", "reason": "validator rejected PSBT"}]}).to_string(), "error: validator rejected PSBT");
        for width in [640.0, 900.0] {
            let context = eframe::egui::Context::default();
            let input = eframe::egui::RawInput {
                screen_rect: Some(eframe::egui::Rect::from_min_size(eframe::egui::Pos2::ZERO, eframe::egui::vec2(width, 1100.0))),
                ..Default::default()
            };
            let mut right_edge = 0.0;
            let mut output = context.run_ui(input, |root_ui| {
                eframe::egui::CentralPanel::default().show(root_ui, |ui| {
                    app.coordinator_ui(ui, false);
                    right_edge = ui.min_rect().right();
                });
            });
            let mut texts = Vec::new();
            for shape in &output.shapes { text(&shape.shape, &mut texts); }
            assert!(texts.iter().any(|text| text == "Evidence scope: interop-only"));
            assert!(texts.iter().any(|text| text == "Execution: failed"));
            assert!(texts.iter().any(|text| text == "Failed stage: validators"));
            assert!(texts.iter().any(|text| text == "Raw transaction"));
            assert!(texts.iter().any(|text| text == "validator rejected PSBT"));
            assert!(right_edge <= width, "Coordinator view overflows at {width}: {right_edge}");
            output.textures_delta.clear();
        }
    }

    #[test]
    fn coordinator_view_says_release_only_on_baseline_profiles() {
        fn text(shape: &eframe::egui::epaint::Shape, texts: &mut Vec<String>) {
            match shape {
                eframe::egui::epaint::Shape::Text(item) => texts.push(item.galley.text().to_owned()),
                eframe::egui::epaint::Shape::Vec(shapes) => {
                    for shape in shapes { text(shape, texts); }
                }
                _ => {}
            }
        }
        let failed = json!({"status": "failed", "failed_stage": "validators", "stages": []}).to_string();
        for (profile, release) in [(0, true), (super::LIVE_PROFILE, false)] {
            let mut app = coordinator_app();
            app.profile = profile;
            app.finish(Action::CoordinatorRun, 1, &failed, "");
            let context = eframe::egui::Context::default();
            let output = context.run_ui(eframe::egui::RawInput::default(), |root_ui| {
                eframe::egui::CentralPanel::default().show(root_ui, |ui| app.coordinator_ui(ui, false));
            });
            let mut texts = Vec::new();
            for shape in &output.shapes { text(&shape.shape, &mut texts); }
            let has = |prefix: &str| texts.iter().any(|text| text.starts_with(prefix));
            assert_eq!(has("Release gate: not satisfied"), release, "profile {profile}");
            assert_eq!(has("Roundtrip failed (exit 1)"), !release, "profile {profile}");
            assert_eq!(has("Runs as a release"), release, "profile {profile}");
            assert_eq!(has("Development run"), !release, "profile {profile}");
        }
    }

    #[test]
    fn completed_roundtrip_on_live_does_not_blame_the_release_gate() {
        let mut app = coordinator_app();
        app.profile = super::LIVE_PROFILE;
        app.finish(Action::CoordinatorRun, 1, &json!({"status": "completed", "stages": []}).to_string(), "");
        assert!(!app.message.contains("release"));
    }

    #[test]
    fn completed_roundtrip_without_release_evidence_keeps_its_execution_status() {
        let mut app = coordinator_app();
        let summary = json!({"status": "completed", "verification_scope": "not-evidence",
            "interop_lab_check": "not-run", "manifest": "manifest.json", "raw_tx": "raw.tx", "stages": []});
        app.finish(Action::CoordinatorRun, 1, &summary.to_string(), "");
        assert_eq!(app.coordinator.summary, Some(summary));
        assert_eq!(app.coordinator.exit_code, Some(1));
        assert!(app.coordinator.error.is_none());
        assert!(app.message.contains("Roundtrip completed"));
    }

    #[test]
    fn run_and_comparison_default_to_the_bip375_baseline() {
        let app = App::new(std::env::temp_dir());
        assert_eq!(super::PROFILES[app.profile].1, "baseline/interop.yaml");
        assert_eq!(COMPARISON_BASELINES[app.comparison_baseline].1, "baseline/interop.lock");
    }

    #[test]
    fn affected_preview_uses_one_backend_or_all_scenarios() {
        let comparison = json!({"checkouts": [
            {"name": "jade", "status": "ahead", "dirty": false},
            {"name": "coldcard", "status": "matches", "dirty": false}
        ]});
        assert_eq!(PROJECTS[affected_project(&comparison).unwrap()], "jade");
        let dirty = json!({"checkouts": [{"name": "caravan", "status": "matches", "dirty": true}]});
        assert_eq!(PROJECTS[affected_project(&dirty).unwrap()], "caravan");
        for rows in [
            json!([{"name": "jade", "status": "ahead"}, {"name": "coldcard", "status": "behind"}]),
            json!([{"name": "embit", "status": "ahead"}]),
            json!([{"name": "silent-pay", "status": "missing"}]),
            json!([{"name": "bip375-test-generator", "status": "unpinned"}]),
        ] {
            assert_eq!(affected_project(&json!({"checkouts": rows})), Some(0));
        }
        assert_eq!(affected_project(&json!({"checkouts": [{"name": "jade", "status": "matches", "dirty": false}]})), None);
    }

    #[test]
    fn audit_baseline_does_not_switch_the_run_profile_or_gate() {
        for (_, lock) in COMPARISON_BASELINES {
            let compare = cli_arguments("interop.yaml", "jade", false, Action::Compare, Some(lock), None);
            assert_eq!(&compare[4..], &["compare", "--baseline-lock", lock]);
            for action in [Action::Preview, Action::Check] {
                let args = cli_arguments("interop.yaml", "jade", true, action, Some(lock), None);
                assert_eq!(&args[..5], &["-m", "bip375_interop.cli", "--config", "interop.yaml", "--allow-dirty"]);
                assert!(args.contains(&"--exhaustive".to_string()));
                assert!(!args.contains(&"--release".to_string()));
                assert_eq!(&args[args.len()-2..], &["--baseline-lock", lock]);
            }
        }
        let baseline = cli_arguments("baseline-musig2/interop.yaml", "harness", false, Action::Check, None, None);
        assert!(baseline.contains(&"--release".to_string()));
        assert!(!baseline.contains(&"--baseline-lock".to_string()));
    }

    #[test]
    fn refreshed_comparison_preserves_the_tested_snapshot() {
        let mut app = App::new(std::env::temp_dir());
        let tested = json!({"baseline_lock": "baseline/interop.lock", "lock_sha256": "old-lock",
            "checkouts": [{"name": "caravan", "path": "/src/caravan", "revision": "abc",
                "status": "matches", "dirty": true, "diff_sha256": "tested-diff"}]});
        let summary = json!({"baseline_comparison": tested});
        app.finish(Action::Check, 0, &summary.to_string(), "");
        let mut current = tested.clone();
        current["checkouts"][0]["diff_sha256"] = json!("new-diff");
        app.finish(Action::Compare, 0, &current.to_string(), "");
        assert_eq!(app.summary.as_ref().unwrap()["baseline_comparison"], tested);
        assert_ne!(comparison_state(app.comparison.as_ref().unwrap()), comparison_state(&tested));

        let preview = json!({"cases": [], "baseline_comparison": tested});
        app.finish(Action::Preview, 0, &preview.to_string(), "");
        assert_eq!(comparison_state(app.comparison.as_ref().unwrap()), comparison_state(&tested));
        current["lock_sha256"] = json!("new-lock");
        assert_ne!(comparison_state(&current), comparison_state(&tested));
    }

    #[test]
    fn comparison_status_keeps_dirty_and_commit_differences_visible() {
        assert_eq!(comparison_status(&json!({"status": "matches", "dirty": true})), "Uncommitted changes");
        assert_eq!(comparison_status(&json!({"status": "ahead", "ahead": 3, "dirty": true})), "3 ahead + uncommitted");
        assert_eq!(comparison_status(&json!({"status": "diverged", "ahead": 2, "behind": 4})), "Diverged: 2 ahead, 4 behind");
    }

    #[test]
    fn progress_refreshes_the_comparison_before_a_preflight_failure() {
        let mut app = App::new(std::env::temp_dir());
        let comparison = json!({"checkouts": [{"name": "caravan", "status": "matches", "dirty": true}]});
        app.sender.send(super::Event::Progress(json!({"stage": "baseline-comparison", "comparison": comparison}))).unwrap();
        app.sender.send(super::Event::Finished(Action::Check, 2, String::new(), "error: preflight failed".into())).unwrap();
        app.receive();
        assert_eq!(app.comparison, Some(comparison));
        assert!(app.summary.is_none());
        assert!(app.message.contains("preflight failed"));
    }

    #[test]
    fn verification_report_replaces_the_old_preview_and_allows_a_new_one() {
        let preview = json!({"cases": [{"scenario": "case", "status": "selected"}]});
        let summary = json!({"counts": {"passed": 1, "failed": 0, "blocked": 0, "completed": 0}});
        for exit_code in [0, 1] {
            let mut app = App::new(std::env::temp_dir());
            app.finish(Action::Preview, 0, &preview.to_string(), "");
            assert!(app.selection.is_some());

            app.finish(Action::Check, exit_code, &summary.to_string(), "");
            assert!(app.selection.is_none());
            assert_eq!(app.summary, Some(summary.clone()));

            app.finish(Action::Preview, 0, &preview.to_string(), "");
            assert_eq!(app.selection, Some(preview.clone()));
        }

        let mut app = App::new(std::env::temp_dir());
        app.finish(Action::Preview, 0, &preview.to_string(), "");
        app.finish(Action::Check, 2, "", "error: preflight failed");
        assert_eq!(app.selection, Some(preview));
        assert!(app.summary.is_none());
    }

    #[test]
    fn comparison_renders_at_desktop_widths_with_a_reviewed_delta() {
        let mut app = App::new(std::env::temp_dir());
        app.set_comparison(json!({"checkouts": [
            {"name": "bip375-test-generator", "status": "unpinned", "revision": "a".repeat(40)},
            {"name": "seedsigner", "status": "diverged", "ahead": 155, "behind": 9,
                "baseline_revision": "b".repeat(40), "revision": "c".repeat(40),
                "path": "/Users/test/src/seedsigner", "changed_files": ["src/signing.py"],
                "commits": [{"revision": "c".repeat(40), "subject": "Update signing"}]},
            {"name": "caravan", "status": "matches", "dirty": true, "uncommitted_files": ["src/psbt.ts"]}
        ]}));
        app.reviewed_checkout = Some("seedsigner".into());
        for width in [640.0, 900.0] {
            let context = eframe::egui::Context::default();
            let input = eframe::egui::RawInput {
                screen_rect: Some(eframe::egui::Rect::from_min_size(eframe::egui::Pos2::ZERO, eframe::egui::vec2(width, 800.0))),
                ..Default::default()
            };
            let mut right_edge = 0.0;
            let mut output = context.run_ui(input, |root_ui| {
                eframe::egui::CentralPanel::default().show(root_ui, |ui| {
                    app.comparison_ui(ui, false);
                    right_edge = ui.min_rect().right();
                });
            });
            output.textures_delta.clear();
            assert!(!output.shapes.is_empty());
            assert!(right_edge <= width, "Comparison overflows at width {width}: {right_edge}");
        }
    }

    #[test]
    fn live_checkout_status_stays_hidden_when_the_comparison_is_cleared() {
        fn has_checkout_heading(shape: &eframe::egui::epaint::Shape) -> bool {
            match shape {
                eframe::egui::epaint::Shape::Text(text) => text.galley.text() == "Checkout status",
                eframe::egui::epaint::Shape::Vec(shapes) => shapes.iter().any(has_checkout_heading),
                _ => false,
            }
        }
        let mut app = App::new(std::env::temp_dir());
        app.doctor = Some(json!([{"name": "caravan", "revision": "abc", "dirty": true}]));
        for (profile, comparison, expected_visible) in [
            (super::LIVE_PROFILE, Some(json!({"checkouts": []})), false),
            (super::LIVE_PROFILE, None, false),
            (0, None, true),
        ] {
            app.profile = profile;
            app.comparison = comparison;
            let context = eframe::egui::Context::default();
            let input = eframe::egui::RawInput {
                screen_rect: Some(eframe::egui::Rect::from_min_size(eframe::egui::Pos2::ZERO, eframe::egui::vec2(800.0, 600.0))),
                ..Default::default()
            };
            let mut output = context.run_ui(input, |root_ui| {
                eframe::egui::CentralPanel::default().show(root_ui, |ui| {
                    app.checkout_status_ui(ui);
                });
            });
            output.textures_delta.clear();
            assert_eq!(output.shapes.iter().any(|shape| has_checkout_heading(&shape.shape)), expected_visible);
        }
    }

    fn git(root: &Path, args: &[&str]) {
        assert!(Command::new("git")
            .arg("-C")
            .arg(root)
            .args(args)
            .status()
            .unwrap()
            .success());
    }

    #[test]
    fn live_profile_uses_main_checkout_and_preserves_an_existing_copy() {
        let temp = std::env::temp_dir().join(format!(
            "bip375-gui-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let main = temp.join("main");
        let worktree = temp.join("worktree");
        std::fs::create_dir_all(&main).unwrap();
        git(&main, &["init", "-q"]);
        git(
            &main,
            &[
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "initial",
            ],
        );
        git(
            &main,
            &[
                "worktree",
                "add",
                "-q",
                "--detach",
                worktree.to_str().unwrap(),
            ],
        );
        let source = main.join("interop.yaml");
        std::fs::write(&source, "checkouts: {}\n").unwrap();

        assert_eq!(
            live_profile_source(&worktree),
            source.canonicalize().unwrap()
        );
        create_live_profile(&worktree, &source).unwrap();
        assert_eq!(
            std::fs::read_to_string(worktree.join("interop.yaml")).unwrap(),
            "checkouts: {}\n"
        );
        assert!(create_live_profile(&worktree, &source).is_err());

        std::fs::remove_file(&source).unwrap();
        let example = worktree.join("config/interop.example.yaml");
        std::fs::create_dir_all(example.parent().unwrap()).unwrap();
        std::fs::write(&example, "checkouts: {}\n").unwrap();
        assert_eq!(live_profile_source(&worktree), example);

        git(
            &main,
            &["worktree", "remove", "--force", worktree.to_str().unwrap()],
        );
        std::fs::remove_dir_all(&temp).unwrap();
    }

    #[test]
    fn setup_link_follows_checkout_errors_and_the_guide_exists() {
        assert!(needs_setup("Could not complete: preflight failed:\n  - caravan: x is not built"));
        assert!(needs_setup("Could not complete: spdk: missing checkout /tmp/spdk"));
        assert!(needs_setup("Could not complete: spdk: expected 7df4615, found f93de4d"));
        assert!(!needs_setup("Check finished. Review coverage and findings below."));
        let guide = Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(SETUP_GUIDE);
        assert!(std::fs::read_to_string(guide).unwrap().contains("### Setting up a baseline"));
    }

    #[test]
    fn report_link_encodes_spaces_in_the_local_path() {
        let path = std::env::temp_dir().join(format!("bip375 report {}.html", std::process::id()));
        std::fs::write(&path, "<!doctype html>").unwrap();
        let url = report_url(&path).unwrap();
        assert_eq!(url.scheme(), "file");
        assert!(url.as_str().contains("%20report%20"));
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn only_musig2_harness_uses_release_gate() {
        assert_eq!(check_mode("interop.yaml", "harness"), "--exhaustive");
        assert_eq!(
            check_mode("baseline/interop.yaml", "harness"),
            "--exhaustive"
        );
        assert_eq!(
            check_mode("baseline-musig2/interop.yaml", "harness"),
            "--release"
        );
        assert_eq!(
            check_mode("baseline-musig2/interop.fetched.yaml", "harness"),
            "--release"
        );
        assert_eq!(
            check_mode("baseline-musig2/interop.yaml", "jade"),
            "--exhaustive"
        );
    }

    #[test]
    fn cli_path_finds_user_tools_from_a_desktop_app() {
        let root = Path::new("/tmp/interop");
        let path = cli_path(
            root,
            OsStr::new("/usr/bin:/bin"),
            Some(OsStr::new("/Users/test")),
        )
        .unwrap();
        let paths: Vec<_> = std::env::split_paths(&path).collect();
        assert!(paths.contains(&Path::new("/opt/homebrew/bin").to_path_buf()));
        assert!(paths.contains(&Path::new("/usr/local/bin").to_path_buf()));
        assert!(paths.contains(&Path::new("/Users/test/.local/bin").to_path_buf()));
        assert!(paths.contains(&Path::new("/Users/test/.cargo/bin").to_path_buf()));
    }
}
