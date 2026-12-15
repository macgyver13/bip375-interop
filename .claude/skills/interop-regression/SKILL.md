---
name: interop-regression
description: Run and interpret BIP-375 interop work in this repo with the sp-interop CLI. Evaluates a vector set across projects (who passes, who breaks on a vector change), runs multi-party interop chains or a project's pairwise gate, checks and switches project revisions, and exports findings as candidate vectors. Use when asked to test vectors against projects, compare vector or project revisions, run or triage an interop case, check whether a project is compliant, or turn a finding into a vector.
---

# BIP-375 interop

The harness owns the logic (verdicts, findings, exit codes, report schemas). This skill is
the order of operations and the judgment calls. Do not reimplement harness behavior, and
do not write ad-hoc scripts over report internals when a command already answers the question.

Source of truth: `docs/contract.md` (commands, schemas, exit codes, provider honesty rules).

## Pick the workflow

| Question | Command |
|---|---|
| Which projects pass this vector set? | `vectors run` |
| What does a vector change break? | `vectors run --vectors A --compare B` |
| Did a project change break anything? | `vectors run --compare-provider ID@REV`, then `interop gate --project ID` |
| Do these implementations interoperate end to end? | `interop run` (case YAML or ad-hoc chain) |
| What revision is each project running, is it stale? | `projects status` |
| Is each checkout current with its pushed branch and PR? | `projects status --remote` |
| Turn an interop finding into a vector | `interop export-finding ... --format bip-vector` |

## Commands

Run from the repo root with `.venv/bin/python -m sp_interop.cli` (or `sp-interop` with the
venv active). Global flags go before the subcommand: `--config PATH`, `--allow-dirty`.

```sh
# Projects: what runs, where, and whether its build is stale
sp-interop projects status [ID ...] [--remote]   # --remote: tracked branch and PR heads, no fetch
sp-interop projects revisions bips            # selectable branches, bookmarks, tags
sp-interop projects build ID
sp-interop projects switch ID REV [--build]   # refuses a dirty tree unless --force
sp-interop projects check ID                  # Level 0: manifest, hello, revision, vector smoke
sp-interop projects internal-test coldcard    # Coldcard's own simulator pytest modules; 0 pass, 1 fail, 2 could not run

# Vectors: the coordinator matrix
sp-interop vectors run [--vectors FILE|bips@REV] [--provider a,b] [--role judge] \
    [--section valid,invalid] [--markdown] [--json]
sp-interop vectors run --vectors bips@NEW --compare bips@OLD --role judge --json
sp-interop vectors run --compare-provider spdk@OLD_REV --provider spdk --json
sp-interop vectors diff BEFORE/report.json AFTER/report.json --markdown
sp-interop vectors export REPORT --format markdown [--vector invalid:12]

# Interop: real chains, ground truth is tx-verify plus independent receiver scans
sp-interop interop gate --project ID [--budget 10m] [--dry-run]
sp-interop interop run cases/NAME.yaml
sp-interop interop run --coordinator btclib --signer jade --signer coldcard [--finalizer spdk] [--receiver spdk]
sp-interop interop replay REPORT CASE_ID
sp-interop interop export-finding REPORT CASE_ID --format bip-vector
```

Every run writes `artifacts/runs/<run_id>/report.json`. With `--json` the command prints the
run id, report path, summary, and exit code. Read the report for detail; `vectors export
--format markdown` gives a paste-ready table for a PR or issue.

The desktop app (`sp-interop ui`) runs these same commands; agents use the CLI.

## Reading the result

- Exit 0: clean, or every finding matches a rule in `findings.yaml`. Exit 1: an unmatched
  finding, a failing vector cell, or a runtime error. Exit 2: configuration or preflight
  failure, nothing ran. Fix the named problem.
- Vector cell statuses: `pass`, `fail`, `differs`, `unsupported`, `error`. `unsupported`
  means the project does not implement that role or task: a coverage gap, not a failure.
- `coverage_gaps` lists providers that were not installed and why. Report them; do not
  read their absence as a pass.
- A `--compare` run classifies each cell change as a regression, improvement, shift,
  addition, or removal. Lead with regressions.
- `rule_ids` (psbt-spec `GEN-*` General and `ROLE-*` Role rule IDs) appear only when the
  optional `psbt-spec` judge is configured. They are annotations from psbt-spec, not ground
  truth: a split between psbt-spec and bip375-reference is a finding about one of them.
- A provider shim reports only what its upstream project does. When a project accepts a
  vector it should reject, that is the project's gap; never add validation to a shim to
  make a cell pass.
- A dirty checkout is refused unless `--allow-dirty` is set. A dirty run is not
  reproducible; say so in the report.
- Do not pipe a run through `tail` to shorten it: the exit status becomes `tail`'s.
  Redirect to a file instead.

## Report

Lead with the answer to the question asked, then only what changed:

- Revisions tested: the vector source (and comparison source), and each project's
  revision from the report, with any stale or dirty warnings.
- Counts per project, then a table of the non-passing or changed cells (vector, project,
  status, reason, rule IDs when present).
- For interop runs: each case's verdict, the hop and provider of each finding, and the
  ground truth (script verdict, receivers found).
- Anything you could not check, and what you assumed.

## Version control

Use each repo's own tool: jj where the checkout has `.jj` (bips, silent-pay,
bip375-test-generator, coldcard-firmware, spdk; read the tip with `jj log -r @`), git
otherwise. `projects status` shows which VCS each checkout uses.

Changes to this repo are committed with git. Keep messages short, with no co-author
trailers and no em or en dashes. Do not push or open a PR unless asked.
