//! The "v2 runs" view: runs under artifacts/v2, the Case detail screen, and the case run action.

use crate::v2_report::{self, Case, Hop, Report, Run};
use eframe::egui::{self, Color32, RichText, Visuals};
use serde_json::Value;
use std::collections::BTreeSet;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver, Sender};
use std::time::{Duration, SystemTime};

#[derive(Clone, Copy, PartialEq, Default)]
enum Prevouts {
    #[default]
    Offline,
    Regtest,
}

#[derive(Default)]
pub struct State {
    loaded: bool,
    runs: Vec<Run>,
    selected_run: Option<PathBuf>,
    selected_case: Option<String>,
    selected_hop: Option<usize>,
    case_path: String,
    prevouts: Prevouts,
    job: Option<Job>,
    progress: String,
    message: String,
    error: Option<String>,
}

struct Job {
    receiver: Receiver<Event>,
    started: SystemTime,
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
    open_html: Option<PathBuf>,
}

pub fn show(ui: &mut egui::Ui, state: &mut State, root: &Path) {
    state.receive(root);
    if !state.loaded {
        state.reload(root);
    }
    if state.job.is_some() {
        ui.ctx().request_repaint_after(Duration::from_millis(100));
    }
    run_form(ui, state, root);
    ui.separator();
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
            case_list(ui, report, state.selected_case.as_deref(), &mut picks);
        }
        if let Some((run, report, case)) = state.current() {
            case_detail(ui, run, report, case, state.selected_hop, &mut picks);
        }
    });
    state.apply(picks);
}

impl State {
    fn reload(&mut self, root: &Path) {
        self.runs = v2_report::load_runs(root);
        self.loaded = true;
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

    fn start(&mut self, root: &Path) {
        let case = self.case_path.trim().to_owned();
        let (sender, receiver) = mpsc::channel();
        let root = root.to_path_buf();
        let prevouts = self.prevouts;
        self.job = Some(Job { receiver, started: SystemTime::now() });
        self.progress = "Starting case run".into();
        self.message = format!("Running {case}.");
        self.error = None;
        std::thread::spawn(move || {
            let (code, stdout, stderr) = run_case(&root, &case, prevouts, sender.clone())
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
                self.finish(root, job.started, code, &stdout, &stderr);
            }
        }
    }

    fn finish(&mut self, root: &Path, started: SystemTime, code: i32, stdout: &str, stderr: &str) {
        self.error = (code != 0).then(|| {
            let detail = stderr.trim().trim_start_matches("error: ");
            if detail.is_empty() {
                format!("exit code {code} with no stderr output")
            } else {
                detail.to_owned()
            }
        });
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
                self.message = if code == 0 {
                    "Case run finished. Every finding matches a rule.".into()
                } else {
                    "Case run finished with findings that no rule matches (exit 1).".into()
                };
            }
            (0 | 1, None) => {
                self.message = format!("Case run finished, but no report.json was found under {}.", v2_report::RUNS_DIR);
            }
            _ => self.message = format!("Case run failed (exit {code})."),
        }
    }
}

fn run_form(ui: &mut egui::Ui, state: &mut State, root: &Path) {
    ui.strong("Run a case");
    ui.horizontal_wrapped(|ui| {
        ui.label("Case file");
        ui.add(
            egui::TextEdit::singleline(&mut state.case_path)
                .hint_text("case YAML, relative to the repo root")
                .desired_width(360.0),
        );
        ui.radio_value(&mut state.prevouts, Prevouts::Offline, "Offline");
        ui.radio_value(&mut state.prevouts, Prevouts::Regtest, "Regtest");
        let idle = state.job.is_none() && !state.case_path.trim().is_empty();
        if ui.add_enabled(idle, egui::Button::new("Run case")).clicked() {
            state.start(root);
        }
    });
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

fn run_list(ui: &mut egui::Ui, state: &State, picks: &mut Picks) {
    if state.runs.is_empty() {
        ui.label(format!("No runs under {}/ yet. Run a case file above to create one.", v2_report::RUNS_DIR));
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
                (hop.provider.clone(), None),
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
    ui.strong(format!("{title}: hop {} {} on {}", hop.n, hop.role, hop.provider));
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
        .map(|hop| format!("{} {}", hop.role, hop.provider))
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

fn case_run_arguments(case: &str, prevouts: Prevouts) -> Vec<String> {
    let mut args = vec!["-m", "sp_interop.cli", "case", "run", case, "--progress-json"];
    if prevouts == Prevouts::Regtest {
        args.extend(["--chain", "regtest"]);
    }
    args.into_iter().map(str::to_string).collect()
}

fn run_case(
    root: &Path,
    case: &str,
    prevouts: Prevouts,
    sender: Sender<Event>,
) -> Result<(i32, String, String), String> {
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
        .args(case_run_arguments(case, prevouts));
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
    fn progress_events_read_as_one_line() {
        let event = json!({"event": "hop", "n": 2, "role": "sign", "provider": "coldcard", "status": "ok"});
        assert_eq!(describe_progress(&event), "hop 2 sign coldcard ok");
    }

    #[test]
    fn nonzero_exit_shows_stderr_and_frees_the_job() {
        let (sender, receiver) = mpsc::channel();
        let mut state = State {
            job: Some(Job { receiver, started: SystemTime::now() }),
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
        assert_eq!(state.message, "Case run failed (exit 2).");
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
            job: Some(Job { receiver, started: SystemTime::UNIX_EPOCH }),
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
        assert!(state.error.is_none());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn case_detail_renders_the_judge_split_and_final_transaction_at_desktop_widths() {
        let report = v2_report::parse(include_str!("../tests/fixtures/report-sample.json")).unwrap();
        let dir = PathBuf::from("/nonexistent/artifacts/v2/run");
        let mut state = State {
            loaded: true,
            runs: vec![Run { dir: dir.clone(), report: Ok(report) }],
            selected_run: Some(dir),
            selected_case: Some("sp-judge-split".into()),
            ..Default::default()
        };
        for width in [640.0, 900.0] {
            let context = egui::Context::default();
            let input = egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(width, 1100.0))),
                ..Default::default()
            };
            let mut right_edge = 0.0;
            let mut output = context.run_ui(input, |root_ui| {
                egui::CentralPanel::default().show(root_ui, |ui| {
                    show(ui, &mut state, Path::new("/nonexistent"));
                    right_edge = ui.min_rect().right();
                });
            });
            let mut texts = Vec::new();
            for shape in &output.shapes {
                text(&shape.shape, &mut texts);
            }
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
            output.textures_delta.clear();
        }
    }
}
