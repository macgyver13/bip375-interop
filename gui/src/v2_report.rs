//! Reader for the `sp-interop.report/1` JSON that `sp_interop.report` writes.
//!
//! Every struct defaults its missing fields and ignores keys it does not know,
//! so later milestones can add keys without breaking this view.

use crate::v2_overview::Overview;
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

pub const SCHEMA: &str = "sp-interop.report/1";
pub const RUNS_DIR: &str = "artifacts/v2";
pub const REPORT_JSON: &str = "report.json";

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Report {
    pub schema: String,
    pub run_id: String,
    pub mode: String,
    /// The mode in words, when the report gives one. Empty otherwise.
    pub mode_label: String,
    pub started: String,
    pub backend: String,
    pub checkouts: BTreeMap<String, Checkout>,
    pub cases: Vec<Case>,
    pub coverage: Coverage,
    /// Present on `vectors` reports only.
    pub vectors: Option<Vectors>,
    /// Present on `fuzz` reports only.
    pub fuzz: Option<Fuzz>,
    /// Written by reports that summarize their findings. Without it the view computes one.
    pub overview: Option<Overview>,
}

/// The `fuzz` block of a fuzz-mode report: the seed and budget the run used and why it stopped.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Fuzz {
    pub seed: Value,
    pub budget: String,
    pub max_cases: Option<u64>,
    pub regtest_sample: f64,
    pub stopped: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Coverage {
    pub gaps: Vec<Gap>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Gap {
    pub provider: String,
    pub reason: Option<String>,
    /// Extra pairwise cases the provider would add (gate, fuzz). Older vector
    /// reports wrote the role list here as text, so either shape is accepted.
    pub would_add: Value,
    /// Roles the provider would test (vector tier).
    pub roles: Vec<String>,
}

impl Gap {
    /// "3 pairwise cases", or the roles it would test, for display.
    pub fn what_it_adds(&self) -> String {
        match &self.would_add {
            Value::Number(count) => format!("{count} pairwise cases"),
            Value::String(text) => text.clone(),
            _ => self.roles.join(", "),
        }
    }
}

/// The `vectors` block of a vectors-mode report: outcome counts per provider and
/// workflow role, and agreement counts per judge.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Vectors {
    pub roles: BTreeMap<String, BTreeMap<String, Outcomes>>,
    pub judges: BTreeMap<String, Agreement>,
    /// The `checkout@rev` the vectors came from, when the run was given a target.
    pub source: Option<Revision>,
    /// The bips revision the reference judge ran at, when it was pinned.
    pub spec: Option<Revision>,
    pub warnings: Vec<String>,
    /// Present when the run was compared with a baseline vectors run.
    pub changes: Option<Changes>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Revision {
    pub target: String,
    pub commit: String,
}

/// What moved between the baseline vectors run and this one, paired by vector description.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Changes {
    /// The baseline run's id.
    pub baseline: String,
    pub items: Vec<Change>,
    pub added: Vec<VectorRef>,
    pub removed: Vec<VectorRef>,
    pub persisting: Vec<Persisting>,
    pub psbt_changed: Vec<VectorRef>,
}

/// One judge (or workflow provider:role) whose status on one vector changed.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Change {
    pub section: String,
    pub description: String,
    pub subject: String,
    pub before: String,
    pub after: String,
    pub reason: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct VectorRef {
    pub section: String,
    pub description: String,
}

/// A judge or provider:role on the wrong side of a vector in both runs.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Persisting {
    pub section: String,
    pub description: String,
    pub subject: String,
    pub status: String,
    pub reason: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Outcomes {
    pub pass: u64,
    pub differs: u64,
    pub fail: u64,
    pub unsupported: u64,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Agreement {
    pub agree: u64,
    pub disagree: u64,
    #[serde(rename = "n/a")]
    pub not_applicable: u64,
    #[serde(rename = "not comparable")]
    pub not_comparable: u64,
    pub error: u64,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Checkout {
    pub dirty: bool,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Case {
    pub id: String,
    /// "valid", "invalid", "task" or "workflow" on vectors reports; empty elsewhere.
    pub kind: String,
    /// The vector's description on vectors reports; empty elsewhere.
    pub description: String,
    /// A one-line human description of the case.
    pub label: String,
    pub seed: Value,
    pub status: String,
    pub backend: String,
    pub hops: Vec<Hop>,
    #[serde(rename = "final")]
    pub final_result: Option<Final>,
    pub findings: Vec<Finding>,
    /// Present when the fuzzer shrank a case with a finding that matches no rule.
    pub shrunk: Option<Shrunk>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Shrunk {
    pub spec: Value,
    pub attempts: u64,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Hop {
    pub n: u64,
    pub role: String,
    /// Null on a judge hop, which names no provider.
    pub provider: Option<String>,
    pub status: String,
    pub invariants: Invariants,
    pub votes: Vec<Vote>,
    /// Free text such as "resolved-early" or "pruned finalized inputs 0".
    pub note: Option<String>,
    /// "spend" for the hops after the transaction is final; absent on the main lifecycle.
    pub phase: Option<String>,
}

#[derive(Deserialize, Debug)]
#[serde(default)]
pub struct Invariants {
    pub ok: bool,
    pub failures: Vec<String>,
}

impl Default for Invariants {
    /// A hop without an invariants block has passed them.
    fn default() -> Self {
        Self { ok: true, failures: Vec::new() }
    }
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Vote {
    pub judge: String,
    pub verdict: String,
    pub reason: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Final {
    pub script: Script,
    pub receivers: Vec<Receiver>,
    pub mempool: Value,
    pub mined: Value,
    pub spend: Value,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Script {
    pub verdict: String,
    pub reason: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Receiver {
    pub provider: String,
    pub found: Value,
    pub expected: Value,
    pub verdict: String,
    pub reason: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Finding {
    pub class: String,
    pub provider: String,
    pub role: Option<String>,
    pub hop: Option<u64>,
    pub reason: String,
    pub rule: Option<String>,
}

/// One `artifacts/v2/<run>/` directory. An unreadable report is kept so the
/// list can say so instead of hiding the run.
#[derive(Debug)]
pub struct Run {
    pub dir: PathBuf,
    pub report: Result<Report, String>,
}

impl Run {
    pub fn name(&self) -> String {
        self.dir
            .file_name()
            .map_or_else(|| self.dir.display().to_string(), |name| name.to_string_lossy().into_owned())
    }
}

pub fn parse(text: &str) -> Result<Report, String> {
    let report: Report = serde_json::from_str(text).map_err(|error| error.to_string())?;
    if report.schema != SCHEMA {
        return Err(format!("unsupported report schema {:?}, expected {SCHEMA:?}", report.schema));
    }
    Ok(report)
}

/// Every run under the runs directory, newest first. Unreadable reports sort last.
pub fn load_runs(root: &Path) -> Vec<Run> {
    let Ok(entries) = std::fs::read_dir(root.join(RUNS_DIR)) else {
        return Vec::new();
    };
    let mut runs: Vec<Run> = entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|dir| dir.join(REPORT_JSON).is_file())
        .map(|dir| {
            let report = std::fs::read_to_string(dir.join(REPORT_JSON))
                .map_err(|error| error.to_string())
                .and_then(|text| parse(&text));
            Run { dir, report }
        })
        .collect();
    runs.sort_by_key(|run| {
        let (readable, started) = match &run.report {
            Ok(report) => (true, report.started.clone()),
            Err(_) => (false, String::new()),
        };
        std::cmp::Reverse((readable, started, run.name()))
    });
    runs
}

/// The newest `report.json` under the runs directory written at or after `since`.
pub fn report_written_since(root: &Path, since: SystemTime) -> Option<PathBuf> {
    std::fs::read_dir(root.join(RUNS_DIR))
        .ok()?
        .filter_map(Result::ok)
        .filter_map(|entry| {
            let path = entry.path().join(REPORT_JSON);
            let modified = std::fs::metadata(&path).ok()?.modified().ok()?;
            (modified >= since).then_some((modified, path))
        })
        .max_by_key(|(modified, _)| *modified)
        .map(|(_, path)| path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    const SAMPLE: &str = include_str!("../tests/fixtures/report-sample.json");
    const VECTORS: &str = include_str!("../tests/fixtures/report-vectors.json");

    fn sample() -> Report {
        parse(SAMPLE).unwrap()
    }

    fn scratch(name: &str) -> PathBuf {
        let stamp = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).unwrap().as_nanos();
        std::env::temp_dir().join(format!("bip375-v2-{name}-{}-{stamp}", std::process::id()))
    }

    fn write(path: &Path, text: &str) {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    }

    #[test]
    fn clean_case_has_no_findings_and_only_accept_votes() {
        let report = sample();
        let case = &report.cases[0];
        assert_eq!(case.id, "sp-2of2-clean");
        assert_eq!(case.status, "clean");
        assert!(case.findings.is_empty());
        assert_eq!(case.hops.len(), 4);
        assert!(case.hops.iter().flat_map(|hop| &hop.votes).all(|vote| vote.verdict == "accept"));
        let final_result = case.final_result.as_ref().unwrap();
        assert_eq!(final_result.script.verdict, "valid");
        assert_eq!(final_result.receivers.len(), 2);
        assert!(final_result.spend.is_null());
    }

    #[test]
    fn judge_split_names_the_rejecting_judge_and_the_hop_it_is_attributed_to() {
        let case = &sample().cases[1];
        let hop = &case.hops[1];
        assert_eq!((hop.n, hop.provider.as_deref()), (2, Some("coldcard")));
        let reject = hop.votes.iter().find(|vote| vote.verdict == "reject").unwrap();
        assert_eq!(reject.judge, "caravan");
        assert!(reject.reason.contains("script pubkey"));
        assert_eq!(case.findings.len(), 1);
        assert_eq!(case.findings[0].class, "judge-split");
        assert_eq!(case.findings[0].hop, Some(2));
        assert!(case.findings[0].rule.is_none());
    }

    #[test]
    fn provider_error_stops_later_hops_as_skipped_and_missing_blocks_default() {
        let case = &sample().cases[2];
        assert_eq!(case.status, "error");
        assert_eq!(case.hops[1].status, "error");
        assert!(case.hops[1].votes.is_empty());
        for hop in &case.hops[2..] {
            assert_eq!(hop.status, "skipped");
            assert!(hop.votes.is_empty());
            assert!(hop.invariants.ok);
        }
        assert!(case.final_result.is_none());
        assert_eq!(case.findings[0].class, "provider-error");
    }

    #[test]
    fn unknown_keys_are_ignored_and_missing_keys_default() {
        let report = parse(
            r#"{"schema": "sp-interop.report/1", "future": [1, 2],
                "cases": [{"id": "bare", "status": "clean", "extra": {"x": true}}]}"#,
        )
        .unwrap();
        assert_eq!(report.run_id, "");
        assert!(report.checkouts.is_empty());
        assert!(report.cases[0].hops.is_empty());
        assert!(report.cases[0].findings.is_empty());
    }

    #[test]
    fn other_schema_versions_and_non_objects_are_refused() {
        assert!(parse(r#"{"schema": "sp-interop.report/2"}"#).is_err());
        assert!(parse("[]").is_err());
    }

    #[test]
    fn runs_are_listed_newest_first_and_unreadable_reports_last() {
        let root = scratch("runs");
        let report = |name: &str, started: &str| {
            format!(r#"{{"schema": "{SCHEMA}", "run_id": "{name}", "started": "{started}", "cases": []}}"#)
        };
        write(&root.join(RUNS_DIR).join("run-old/report.json"), &report("run-old", "2026-10-19T09:00:00Z"));
        write(&root.join(RUNS_DIR).join("run-new/report.json"), &report("run-new", "2026-10-20T09:00:00Z"));
        write(&root.join(RUNS_DIR).join("run-bad/report.json"), "not json");
        let runs = load_runs(&root);
        let names: Vec<String> = runs.iter().map(Run::name).collect();
        assert_eq!(names, ["run-new", "run-old", "run-bad"]);
        assert!(runs[2].report.is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn report_written_since_finds_only_reports_at_or_after_the_time() {
        let root = scratch("since");
        let path = root.join(RUNS_DIR).join("run-x/report.json");
        write(&path, &format!(r#"{{"schema": "{SCHEMA}"}}"#));
        assert_eq!(report_written_since(&root, SystemTime::UNIX_EPOCH), Some(path));
        assert_eq!(report_written_since(&root, SystemTime::now() + Duration::from_secs(3600)), None);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn vectors_report_carries_outcome_and_agreement_counts() {
        let report = parse(VECTORS).unwrap();
        assert_eq!(report.mode, "vectors");
        let vectors = report.vectors.as_ref().unwrap();
        let coldcard = &vectors.roles["coldcard"]["create"];
        assert_eq!((coldcard.pass, coldcard.differs, coldcard.fail, coldcard.unsupported), (0, 0, 1, 1));
        assert_eq!(vectors.roles["btclib"]["sign"].differs, 1);
        let caravan = &vectors.judges["caravan"];
        assert_eq!((caravan.agree, caravan.disagree, caravan.not_comparable), (4, 2, 1));
        assert_eq!(vectors.judges["btclib"].not_applicable, 1);
    }

    #[test]
    fn vectors_report_carries_source_spec_warnings_and_changes() {
        let report = parse(include_str!("../tests/fixtures/report-vectors-changes.json")).unwrap();
        let vectors = report.vectors.as_ref().unwrap();
        assert_eq!(vectors.source.as_ref().unwrap().target, "bip375-test-generator@lptwtpov");
        assert_eq!(vectors.spec.as_ref().unwrap().target, "bips@master@origin");
        assert_eq!(vectors.warnings.len(), 1);
        let changes = vectors.changes.as_ref().unwrap();
        assert_eq!(changes.baseline, "vectors-20261020T210000Z");
        assert_eq!(changes.items.len(), 4);
        assert_eq!((changes.added.len(), changes.removed.len(), changes.persisting.len()), (1, 1, 1));
        assert_eq!(changes.psbt_changed[0].section, "workflow");
        assert_eq!((report.cases[0].kind.as_str(), report.cases[0].description.as_str()), ("valid", "a valid signed PSBT"));
        // Older vectors reports have none of these.
        let older = parse(VECTORS).unwrap();
        assert!(older.vectors.as_ref().unwrap().changes.is_none());
    }

    #[test]
    fn judge_hops_without_a_provider_and_empty_workflow_steps_parse() {
        let report = parse(VECTORS).unwrap();
        let judge = &report.cases[0].hops[0];
        assert_eq!((judge.role.as_str(), judge.provider.as_deref()), ("judge", None));
        assert!(report.cases[3].hops.is_empty());
        assert_eq!(report.cases[2].hops[1].provider.as_deref(), Some("coldcard"));
    }

    #[test]
    fn coverage_gaps_name_the_provider_reason_and_roles_it_would_add() {
        let report = parse(VECTORS).unwrap();
        let gap = &report.coverage.gaps[0];
        assert_eq!((gap.provider.as_str(), gap.would_add.as_u64()), ("spdk", Some(2)));
        assert_eq!(gap.what_it_adds(), "2 pairwise cases");
        let older: Gap = serde_json::from_str(r#"{"provider": "jade", "would_add": "sign, spend"}"#).unwrap();
        assert_eq!(older.what_it_adds(), "sign, spend");
        let vectors: Gap = serde_json::from_str(r#"{"provider": "jade", "roles": ["sign", "spend"]}"#).unwrap();
        assert_eq!(vectors.what_it_adds(), "sign, spend");
        assert_eq!(gap.reason.as_deref(), Some("checkout spdk is not present"));
        assert!(sample().coverage.gaps.is_empty());
        assert!(sample().vectors.is_none());
    }

    const FUZZ: &str = include_str!("../tests/fixtures/report-fuzz.json");

    #[test]
    fn fuzz_report_carries_seed_shrunk_spec_hop_notes_spend_phase_and_final_spend() {
        let report = parse(FUZZ).unwrap();
        assert_eq!(report.mode, "fuzz");
        let fuzz = report.fuzz.as_ref().unwrap();
        assert_eq!((fuzz.seed.as_u64(), fuzz.max_cases, fuzz.stopped.as_str()), (Some(1234), Some(2), "max-cases"));
        assert_eq!(fuzz.regtest_sample, 0.25);

        let clean = &report.cases[0];
        assert_eq!(clean.backend, "offline");
        assert!(clean.shrunk.is_none());
        assert_eq!(clean.hops[2].note.as_deref(), Some("pruned finalized inputs 0"));
        assert_eq!(clean.hops[3].phase.as_deref(), Some("spend"));
        assert!(clean.hops[0].phase.is_none() && clean.hops[0].note.is_none());
        let spend = &clean.final_result.as_ref().unwrap().spend;
        assert_eq!((spend["verdict"].as_str(), spend["reason"].as_str()), (Some("valid"), Some("")));

        let finding = &report.cases[1];
        assert_eq!(finding.backend, "regtest");
        assert_eq!(finding.hops[0].note.as_deref(), Some("resolved-early"));
        let shrunk = finding.shrunk.as_ref().unwrap();
        assert_eq!(shrunk.attempts, 14);
        assert_eq!(shrunk.spec["outputs"].as_array().map(Vec::len), Some(1));
        let spend = &finding.final_result.as_ref().unwrap().spend;
        assert_eq!(spend["verdict"], "invalid");
        assert_eq!(spend["reason"], "input 1 signature fails");
    }

    #[test]
    fn reports_without_the_fuzz_and_spend_blocks_still_parse() {
        let report = sample();
        assert!(report.fuzz.is_none());
        assert_eq!(report.cases[0].backend, "");
        assert!(report.cases[0].shrunk.is_none());
        assert!(report.cases[0].hops[0].note.is_none());
        assert!(report.cases[0].hops[0].phase.is_none());
        assert!(report.cases[0].final_result.as_ref().unwrap().spend.is_null());
    }

    /// Opt-in check against real runs: `cargo test -- --ignored every_local_report_parses`.
    #[test]
    #[ignore]
    fn every_local_report_parses() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let failures: Vec<String> = load_runs(root)
            .into_iter()
            .filter_map(|run| run.report.err().map(|error| format!("{}: {error}", run.dir.display())))
            .collect();
        assert!(failures.is_empty(), "{failures:#?}");
    }
}
