# Canonical Workflow, Report, and Provider Contract

This document specifies the canonical CLI, JSON report schemas, and provider honesty rules
for `bip375-interop` (`sp-interop`). It is the single source of truth shared by human users
(through the local desktop UI), coding agents (through the CLI and JSON artifacts), and
provider shims.

Every workflow in the desktop UI invokes the exact same Python engine and produces the exact
same JSON schemas specified here.

## 1. Global CLI Conventions and Exit Codes

All commands live under the single `sp-interop` entry point and accept these global flags:

```text
sp-interop [--config PATH] [--allow-dirty] [--psbtlab] <workflow> ...
```

| Global Flag | Default | Meaning |
|---|---|---|
| `--config PATH` | `interop.yaml` | Path to harness configuration mapping checkout names and artifact root. |
| `--allow-dirty` | `false` | Permit running against checkouts with uncommitted changes (still recorded as `dirty: true`). |
| `--psbtlab` | `false` | Also load opt-in `psbt-interop-lab` bridge providers (`providers/psbtlab/*.yaml`). |

Every workflow subcommand also supports:

- `--json`: Print machine-readable JSON to `stdout` (no prose headers or ANSI codes).
- `--progress-json`: Emit one newline-delimited JSON (NDJSON) progress event per line to
  `stderr` as execution proceeds. The desktop UI backend streams these exact events over
  Server-Sent Events (SSE), and agents can consume them directly.

### Standard Exit Codes

| Exit Code | Meaning |
|---|---|
| `0` | Completed cleanly: all assertions passed, or every finding matched a known rule in `findings.yaml` (and no regressions occurred in a comparison). |
| `1` | Completed with failures: at least one unexplained `fail` or `error` cell, an unmatched interop finding, a runtime case error, or a regression under `--compare`. |
| `2` | Usage, configuration, missing checkout, missing required provider, or harness infrastructure error before or outside test evaluation. |

### Progress Event Envelope (stderr NDJSON)

When `--progress-json` is set, each line on `stderr` is a JSON object with `event` and `ts`
(ISO-8601 UTC timestamp):

```json
{"event": "run_start", "ts": "2026-12-07T18:00:00Z", "workflow": "vectors", "run_id": "vectors-20261207T180000Z-a1b2c3", "total": 67}
{"event": "cell_done", "ts": "2026-12-07T18:00:01Z", "vector_id": "valid:0", "project": "btclib", "role": "judge", "status": "pass"}
{"event": "hop_done", "ts": "2026-12-07T18:00:02Z", "case_id": "case-01", "hop": 2, "provider": "coldcard", "role": "contribute", "status": "ok"}
{"event": "build_log", "ts": "2026-12-07T18:00:03Z", "project": "spdk", "line": "Compiling spdk-cli v0.1.0"}
{"event": "run_done", "ts": "2026-12-07T18:00:10Z", "run_id": "vectors-20261207T180000Z-a1b2c3", "exit_code": 0, "report": "artifacts/v2/vectors-20261207T180000Z-a1b2c3/report.json"}
```

## 2. The Three Canonical Workflows

### 2.1 Workflow 1: `sp-interop vectors`

Evaluates a BIP-375 vector set against every installed applicable project (or a selected
subset) through a single task-driven dispatcher, producing one unified `VectorMatrix`
report. Replaces the fragmented `vectors`, `vector-impact`, `vectors-diff`, and
`consumer-test` commands.

#### CLI Signature

```text
sp-interop vectors [run]
  [--vectors PATH_OR_TARGET]
  [--provider ID ...]
  [--role ROLE ...]
  [--spec BIPS_TARGET]
  [--compare PATH_OR_TARGET_OR_REPORT]
  [--compare-provider ID@REV]
  [--section valid|invalid|workflow ...]
  [--task TASK ...]
  [--markdown]
  [--markdown-out PATH]
  [--json]
  [--full-json]
  [--progress-json]

sp-interop vectors diff <before_report.json> <after_report.json>
  [--markdown]
  [--markdown-out PATH]
  [--json]

sp-interop vectors export <report.json>
  --format markdown|bip-vector|silentwitness
  [--vector VECTOR_ID]
  [--out PATH]
```

#### Arguments

- `--vectors PATH_OR_TARGET`: Path to a `bip375_test_vectors.json` file or a
  `checkout@rev` target (for example `bips@master`, `bips@2324@pr`,
  `bip375-test-generator@lptwtpov`). Defaults to the configured `bip375-reference` checkout's
  `bip-0375/bip375_test_vectors.json`.
- `--provider ID`: Repeatable (or comma-separated) project filter. Defaults to all installed
  providers with at least one vector-applicable role (`judge`, `create`, `contribute`,
  `resolve`, `sign`, `finalize`, `extract`).
- `--role ROLE`: Optional role filter (for example `--role judge` to evaluate validators
  only, replacing `--judges-only`).
- `--spec BIPS_TARGET`: Pin `bip375-reference` to a specific `bips@rev` revision. Defaults
  to the same `bips` commit when `--vectors` targets `bips`, otherwise `bips@master@origin`.
- `--compare PATH_OR_TARGET_OR_REPORT`: Compare the primary run against a baseline vector
  file, a baseline `checkout@rev` target, or an existing `VectorMatrix` `report.json` on
  disk. Emits the unified `comparison` block in the resulting `VectorMatrix`.
- `--compare-provider ID@REV`: Compare two revisions of one project on the same vector set
  using the same `comparison` block (`dimension: "project"`).
- `--markdown` / `--markdown-out PATH`: Emit a concise compliance and change-summary
  Markdown table suitable for BIP PRs and upstream issues.
- `--json`: Print compact run metadata (`run_id`, `report`, `summary`, `comparison.totals`,
  `exit_code`) to `stdout`. Use `--full-json` to print the complete `VectorMatrix` object to
  `stdout`. In all runs, the full `VectorMatrix` JSON is written to
  `<artifact_root>/v2/<run_id>/report.json`.

#### Exit Codes

- `0`: Zero unexplained `fail` or `error` cells, and (if `--compare` is set) zero
  regressions.
- `1`: At least one unexplained `fail` or `error` cell, or at least one regression under
  `--compare`.
- `2`: Invalid target, unreadable vector file, unknown provider, or launch failure.

---

### 2.2 Workflow 2: `sp-interop interop`

Verifies end-to-end multi-party interoperability across real implementations:
Coordinator, Signer(s), Finalizer, Extractor, consensus script verification (`tx-verify`),
Receiver scanning (BIP-352), and optional BIP-376 spending.

#### CLI Signature

```text
sp-interop interop gate --project ID
  [--budget DURATION]
  [--seed INT]
  [--chain offline|regtest]
  [--spend]
  [--dry-run]
  [--json]
  [--progress-json]

sp-interop interop run [CASE_SPEC.yaml]
  [--coordinator ID]
  [--signer ID ...]
  [--resolver coordinator|PARTICIPANT_NAME]
  [--finalizer ID]
  [--extractor ID]
  [--receiver ID ...]
  [--spend ID]
  [--judges ID,...]
  [--chain offline|regtest]
  [--json]
  [--progress-json]

sp-interop interop replay <report.json> <case_id>
  [--chain offline|regtest]
  [--json]
  [--progress-json]

sp-interop interop promote <report.json> <case_id>
  [--name PINNED_NAME]
  [--json]

sp-interop interop fuzz --seed INT --budget DURATION
  [--max-cases N]
  [--chain regtest | --regtest-sample FLOAT]
  [--json]
  [--progress-json]

sp-interop interop export-finding <report.json> <case_id>
  --format bip-vector|silentwitness
  [--out PATH]
```

#### Subcommands

- `gate`: Generates and runs pairwise interoperability cases covering every installed
  partner combination for `--project ID` within `--budget` (default `10m`).
- `run`: Runs either a declarative `CASE_SPEC.yaml` or an ad-hoc role chain constructed from
  the `--coordinator`, `--signer`, `--resolver`, `--finalizer`, `--extractor`, `--receiver`,
  and `--spend` flags (the exact flags the desktop UI Custom Chain view uses).
- `replay`: Re-executes a single case from a prior `InteropRun` report and reports whether
  the finding signature reproduced.
- `promote`: Writes a case (using its shrunk spec when available) to `cases/pinned/<name>.yaml`.
- `fuzz`: Secondary CLI capability for seeded combinatorial multi-party differential
  fuzzing with automatic shrinking to a minimal reproducer. Intentionally omitted from
  primary desktop UI chrome.
- `export-finding`: Emits the case's first finding that has a PSBT as a candidate BIP-375
  vector entry (`description`, `task`, `psbt`, `supplementary.interop` provenance). A judge
  finding exports the judged PSBT as `deserialize`; a provider error exports the PSBT that
  provider was given, with its role as the task. bip375-reference's vote on that PSBT adds
  the `fail_` prefix (reject) or leaves `task` null (no vote); `reference_revision` records
  which reference revision cast that vote. `--format silentwitness` is
  not implemented: silentwitness defines cases in Python code and has no case file to import.

#### Output and Exit Codes

All execution subcommands (`gate`, `run`, `replay`, `fuzz`) write an `InteropRun` JSON
report to `<artifact_root>/v2/<run_id>/report.json` and print a JSON summary (`run_id`,
`report`, `summary`, `overview.verdict`, `exit_code`) when `--json` is passed.

- `0`: Every case is `clean`, or every finding matches a known rule in `findings.yaml`.
- `1`: At least one unmatched finding or case runtime `error`.
- `2`: Missing required provider, invalid case spec, or backend startup failure.

---

### 2.3 Workflow 3: `sp-interop projects`

Manages project health, installed status, truthful checkout vs tested revisions, stale-build
detection, revision discovery, branch/commit switching, and 1-click rebuilds. Replaces
`providers`, `providers --delta`, `provider-check`, and `init`.

#### CLI Signature

```text
sp-interop projects status [ID ...] [--hello] [--json]
sp-interop projects build <ID ... | --all> [--json] [--progress-json]
sp-interop projects revisions <ID> [--limit N] [--json]
sp-interop projects switch <ID> <REV> [--build] [--force] [--json]
sp-interop projects check <ID | MANIFEST.yaml> [--json]
sp-interop projects init [--kit] [--dry-run] [--in-place] [--json]
```

#### Subcommands and JSON Output (`sp-interop.projects/1`)

- `status`: Returns `{"schema": "sp-interop.projects/1", "action": "status", "projects": {...}}`.
  Each project object contains:

```json
{
  "id": "spdk",
  "name": "SPDK / rust-psbt",
  "kind": "library",
  "kit": true,
  "installed": true,
  "missing_reason": null,
  "roles": ["create", "resolve", "finalize", "extract", "judge", "receive"],
  "features": ["global-share", "per-input-share", "co-owner", "sighash-default", "label-recipient", "multi-recipient"],
  "checkout": {
    "name": "spdk",
    "path": "/path/to/spdk",
    "vcs": "jj",
    "branch": "main",
    "head_revision": "7df4615a63d87b1f6fab43390c92d2cbbad1a31a",
    "jj_working_copy": null,
    "dirty": false,
    "uncommitted_files": []
  },
  "tested": {
    "runs_version": "rust-psbt@1234abcd spdk@7df4615a",
    "runs_revision": "7df4615a63d87b1f6fab43390c92d2cbbad1a31a",
    "artifact_digest": "sha256:...",
    "revision_matches_checkout": true,
    "mismatch_reason": null
  },
  "build": {
    "buildable": true,
    "stale": false,
    "stale_reason": null,
    "changed_since_build": []
  },
  "hello": {
    "status": "ok",
    "operations": ["hello", "reset", "sp-create", "sp-resolve", "finalize", "extract", "judge", "scan"],
    "missing_roles": []
  }
}
```

- `build`: Rebuilds the named project(s), updates content-addressed build stamps, and emits
  per-project build results plus updated `tested` and `build` blocks.
- `revisions`: Discovers selectable revisions for human UI dropdowns and agent workflows
  across both `git` and `jj`-colocated repositories:

```json
{
  "schema": "sp-interop.projects/1",
  "action": "revisions",
  "project": "bips",
  "vcs": "jj",
  "current": {
    "commit": "abcdef1234567890",
    "change_id": "lptwtpov",
    "label": "master"
  },
  "revisions": [
    {"ref": "master", "kind": "branch", "commit": "abcdef1234567890", "change_id": "lptwtpov", "subject": "bip-0375: update vectors", "date": "2026-12-04T12:00:00Z"},
    {"ref": "2324@pr", "kind": "bookmark", "commit": "1122334455667788", "change_id": "uukqmpnx", "subject": "bip-0375: add fail_sign vectors", "date": "2026-12-03T09:30:00Z"}
  ]
}
```

- `switch`: Switches the project's checkout to `<REV>` (aborting with exit code `2` if the
  working tree is dirty and `--force` is not passed), optionally builds it (`--build`), and
  returns the updated `status` entry.
- `check`: Runs Level 0 validation for one provider: manifest parse, install check, `hello`
  capability verification against declared roles, truthful revision check, and vector smoke
  test.
- `init`: Fetches and builds baseline kit checkouts (or prints the plan with `--dry-run`).

#### Exit Codes

- `0`: Requested inspection, build, switch, init, or check succeeded.
- `1`: A `check` failed role/capability assertions or a `build` failed to compile.
- `2`: Unknown project, invalid revision, dirty tree without `--force`, or missing config.

---

## 3. Unified `VectorMatrix` JSON Schema (`sp-interop.vector-matrix/1`)

All vector evaluations (valid vectors, invalid vectors, signer task vectors, and multi-step
workflow vectors) pass through one task-driven dispatcher and emit a single normalized
`Vector x Project` matrix.

### Normalized Cell Statuses

Every cell in `vectors[i].cells[project_id]` has one of exactly five normalized statuses:

| Status | Semantics | Examples |
|---|---|---|
| `pass` | Project satisfied the vector expectation. | Judge voted `accept` on a `valid` vector or `reject` on an `invalid` vector; signer signed a `sign` vector cleanly or refused a `fail_sign` vector; workflow role output matched expected PSBT/tx and `bip375-reference` accepted. |
| `fail` | Project violated the vector expectation. | Judge voted `reject` on a `valid` vector or `accept` on an `invalid` vector; signer produced a signature on a `fail_sign` vector; role output was rejected by `bip375-reference`, failed to parse, or extracted a transaction with the wrong txid. |
| `differs` | Project produced a valid, non-failing, or conservative outcome that differs from the exact reference expectation. | Role output had field differences from the expected PSBT while `bip375-reference` accepted; extracted tx matched txid with a different witness; signer refused a valid `sign` snapshot (for example waiting for output scripts) or returned `fail_sign` unsigned without error; judge voted on a scoped `valid` vector marked `not_comparable`. |
| `unsupported` | Project does not claim the required role or feature, or natively returned `unsupported` / `n/a`. | `spdk` judge returning `n/a` on an unsigned PSBT; `embit` judge returning `n/a` on a finalized PSBT; `seedsigner` skipped on a co-owned step; `sparrow` skipped on `sign`. |
| `error` | Provider process crashed, timed out, failed `reset`, or violated the wire protocol. | Uncaught exception in provider shim, simulator timeout, malformed JSONL envelope. |

### Top-Level Schema

```json
{
  "schema": "sp-interop.vector-matrix/1",
  "run_id": "vectors-20261207T180000Z-a1b2c3",
  "started": "2026-12-07T18:00:00Z",
  "finished": "2026-12-07T18:00:14Z",
  "source": {
    "kind": "target",
    "path": "/path/to/bip375_test_vectors.json",
    "target": "bips@master",
    "checkout": "bip375-reference",
    "commit": "abcdef1234567890abcdef1234567890abcdef12",
    "version": "1.2.0",
    "warnings": []
  },
  "spec": {
    "target": "bip375-reference@abcdef12",
    "commit": "abcdef1234567890abcdef1234567890abcdef12"
  },
  "projects": {
    "btclib": {
      "id": "btclib",
      "name": "btclib-wallet",
      "kind": "library",
      "installed": true,
      "roles": ["create", "contribute", "resolve", "sign", "finalize", "extract", "judge", "receive"],
      "features": ["global-share", "per-input-share", "co-owner", "label-recipient", "multi-recipient", "resolve-signs"],
      "implementation": {
        "name": "btclib-wallet",
        "version": "0.1.0",
        "source_revision": "0041cba853789bf969a0cfa15496c7b7b9b591a8",
        "artifact_digest": "sha256:..."
      },
      "checkout": {
        "name": "btclib",
        "path": "/path/to/btclib-wallet",
        "head_revision": "0041cba853789bf969a0cfa15496c7b7b9b591a8",
        "jj_working_copy": null,
        "dirty": false,
        "stale": false
      }
    }
  },
  "vectors": [
    {
      "id": "invalid:12",
      "key": "invalid:output script does not match ECDH share",
      "section": "invalid",
      "index": 12,
      "description": "output script does not match ECDH share",
      "task": "fail_sign",
      "expected": "reject",
      "checks": null,
      "workflow": null,
      "psbt_sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "rule_ids": ["GEN-SP-004"],
      "cells": {
        "bip375-reference": {
          "status": "pass",
          "role": "judge",
          "operation": "judge",
          "reason": "reference: output_scripts failed: script mismatch at output 0",
          "differences": [],
          "artifact": null,
          "votes": [],
          "rule_ids": [],
          "finding_rule": null
        },
        "coldcard": {
          "status": "pass",
          "role": "sign",
          "operation": "sp-sign",
          "reason": "refused: rejected: device-rejected: output script mismatch",
          "differences": [],
          "artifact": null,
          "votes": [],
          "rule_ids": [],
          "finding_rule": null
        }
      }
    }
  ],
  "summary": {
    "total_vectors": 67,
    "by_section": {"valid": 24, "invalid": 43, "workflow": 0},
    "by_project": {
      "bip375-reference": {"pass": 67, "fail": 0, "differs": 0, "unsupported": 0, "error": 0}
    },
    "by_project_role": {
      "bip375-reference": {
        "judge": {"pass": 67, "fail": 0, "differs": 0, "unsupported": 0, "error": 0}
      }
    },
    "unmatched_findings": 0
  },
  "comparison": null,
  "coverage_gaps": [],
  "exit_code": 0
}
```

### Multi-Role Vector Dispatch Rule

A project can claim both `judge` and active execution roles (for example `btclib` claims
`judge`, `sign`, `create`, `resolve`, `finalize`, `extract`). In the unified matrix:

- Each row represents one `(vector, role_task)` evaluation unit, or for vectors whose `task`
  is `sign` / `fail_sign`, the matrix records the project's primary applicable role cell
  alongside any secondary role column keyed as `<project_id>` (for its primary role on that
  vector) or `<project_id>:<role>` when a project participates in multiple roles on the same
  vector (for example `btclib:judge` and `btclib:sign`).
- Rows are paired across revisions by stable `key = "{section}:{description}"` (plus
  `role_scope` when split by role), never by positional array index, so inserting or
  reordering vectors never creates spurious diffs.
- `rule_ids` arrays are optional annotations populated only when the optional `psbt-spec`
  bridge is installed and active (empty array `[]` otherwise).

### Unified `comparison` Block

The exact same `comparison` structure is emitted whether comparing two vector revisions
(`dimension: "vectors"`), two revisions of one project (`dimension: "project"`), or two
arbitrary saved reports (`dimension: "mixed"`):

```json
{
  "dimension": "vectors",
  "before": {
    "run_id": "vectors-20261206T120000Z-111111",
    "source": {"target": "bips@master", "commit": "11111111"},
    "spec": {"target": "bips@master", "commit": "11111111"},
    "project_revisions": {"btclib": "0041cba8", "embit": "371b9f28"}
  },
  "after": {
    "run_id": "vectors-20261207T180000Z-a1b2c3",
    "source": {"target": "bip375-test-generator@lptwtpov", "commit": "22222222"},
    "spec": {"target": "bips@master", "commit": "11111111"},
    "project_revisions": {"btclib": "0041cba8", "embit": "371b9f28"}
  },
  "cell_changes": [
    {
      "vector_key": "invalid:output script does not match ECDH share",
      "section": "invalid",
      "description": "output script does not match ECDH share",
      "project": "embit",
      "role": "judge",
      "before_status": "pass",
      "after_status": "fail",
      "before_reason": "embit: rejected",
      "after_reason": "embit: accepted",
      "classification": "regression",
      "notable": true
    }
  ],
  "vectors_added": [],
  "vectors_removed": [],
  "psbt_changed_unchanged_status": [],
  "persisting_failures": [],
  "totals": {
    "regressions": 1,
    "improvements": 0,
    "shifts": 0,
    "added": 0,
    "removed": 0,
    "persisting_failures": 0
  }
}
```

Classification rules for `cell_changes`:

- `regression`: Status moved from `pass` or `differs` to `fail` or `error`, or moved from
  `pass` to `differs`, or a newly added vector landed in `fail` or `error`.
- `improvement`: Status moved from `fail`, `error`, or `differs` to `pass`, or from `error`
  to `fail` or `unsupported`.
- `shift`: Status moved between non-failing states (for example `unsupported` to `differs`).
- `added` / `removed`: Vector present only on one side (marked `notable: true` if an added
  vector lands in `fail`, `differs`, or `error`).

---

## 4. `InteropRun` JSON Schema (`sp-interop.interop-run/1`)

Records end-to-end multi-party role chaining, per-hop PSBT diffs, harness invariants, judge
votes, consensus script verification, BIP-352 receiver scanning, and optional BIP-376 spend
verification.

```json
{
  "schema": "sp-interop.interop-run/1",
  "run_id": "20261207T181000Z-d4e5f6",
  "mode": "gate",
  "started": "2026-12-07T18:10:00Z",
  "finished": "2026-12-07T18:11:05Z",
  "backend": "offline",
  "projects": {
    "btclib": {
      "installed": true,
      "kit": true,
      "implementation": {
        "name": "btclib-wallet",
        "version": "0.1.0",
        "source_revision": "0041cba853789bf969a0cfa15496c7b7b9b591a8",
        "artifact_digest": "sha256:..."
      },
      "checkout": {
        "name": "btclib",
        "head_revision": "0041cba853789bf969a0cfa15496c7b7b9b591a8",
        "dirty": false,
        "stale": false
      },
      "capabilities": {},
      "missing_roles": []
    }
  },
  "cases": [
    {
      "id": "btclib-coldcard-p2wpkh-single",
      "label": "btclib creates, coldcard resolves and signs, btclib finalizes and extracts",
      "seed": 0,
      "backend": "offline",
      "status": "clean",
      "spec": {
        "id": "btclib-coldcard-p2wpkh-single",
        "coordinator": "btclib",
        "participants": [{"name": "alice", "provider": "coldcard", "seed": "alice"}],
        "resolver": "alice",
        "finalizer": "btclib",
        "extractor": "btclib",
        "receivers": ["btclib", "spdk"],
        "spend": null,
        "inputs": [],
        "outputs": [],
        "judges": "all"
      },
      "hops": [
        {
          "n": 1,
          "kind": "create",
          "phase": null,
          "role": "create",
          "operation": "sp-create",
          "provider": "btclib",
          "participant": null,
          "stage": "create",
          "status": "ok",
          "reason": null,
          "artifact": "btclib-coldcard-p2wpkh-single/01-create-btclib.psbt",
          "psbt_diff": {"added": [], "removed": [], "modified": []},
          "invariants": {"ok": true, "failures": []},
          "votes": [
            {"judge": "bip375-reference", "verdict": "accept", "reason": "reference: all BIP-375 checks passed", "rule_ids": []}
          ]
        }
      ],
      "ground_truth": {
        "txid": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "script": {
          "verdict": "valid",
          "provider": "tx-verify",
          "reason": null,
          "inputs": [{"index": 0, "ok": true, "error": null}]
        },
        "receivers": [
          {
            "provider": "spdk",
            "verdict": "found",
            "found": 1,
            "expected": 1,
            "outputs": [{"recipient": "rcpt-0", "vout": 0, "amount_sat": 50000, "label": null}],
            "reason": null
          }
        ],
        "spend": null,
        "mempool": null,
        "mined": null
      },
      "findings": [],
      "shrunk": null
    }
  ],
  "overview": {
    "verdict": "explained",
    "cases": {"total": 1, "clean": 1, "known": 0, "stopped": 0, "new": 0},
    "ground_truth": {
      "script_valid": 1,
      "script_total": 1,
      "found": 1,
      "found_expected": 1,
      "stopped": 0,
      "spent": 0,
      "spend_attempted": 0,
      "mempool": 0,
      "mined": 0,
      "regtest_cases": 0
    },
    "causes": [],
    "grid": {"roles": ["create", "contribute", "resolve", "sign", "finalize", "extract", "spend"], "rows": []}
  },
  "coverage_gaps": [],
  "fuzz": null,
  "replay_of": null,
  "summary": {"cases": 1, "clean": 1, "known": 0, "unmatched": 0, "errors": 0, "not_run": []},
  "exit_code": 0
}
```

### Ground Truth Semantics

- **Script verification (`ground_truth.script`)**: Runs `tx-verify` (`libbitcoinconsensus`
  with `VERIFY_ALL_PRE_TAPROOT | VERIFY_TAPROOT`) on the extracted raw transaction against
  all spent prevouts. Validated on both `offline` and `regtest` backends.
- **Receiver scanning (`ground_truth.receivers`)**: Runs each configured independent BIP-352
  scanner (`btclib`, `spdk`) over the extracted transaction and spent prevouts, comparing
  found `(recipient, vout, amount_sat, label)` tuples against the case intent.
- **BIP-376 spend (`ground_truth.spend`)**: When `spec.spend` is present, builds a spend
  PSBT spending the received Silent Payment output, runs the spender (`sp-spend`),
  finalizes, extracts, and verifies the spend transaction with `tx-verify` (and regtest
  mempool/mining when `--chain regtest`).
- **Judge votes (`hops[k].votes`)**: Informative and recorded as `judge-split` findings on
  disagreement, never halting the hop chain so ground truth is still reached whenever
  possible.

---

## 5. Thin Provider Honesty Contract

Provider shims speak the `sp-interop.provider/0.1` JSONL protocol over `stdin`/`stdout`.
To keep evaluation results trustworthy for BIP authors and implementers, every provider shim
(and any helper script or binary it launches) must obey these rules.

### Normative Rules

1. **Delegate protocol behavior strictly to upstream code.**
   A shim MUST invoke only what the upstream project actually implements (its PSBT parser,
   validator, coordinator, signer, finalizer, extractor, scanner, or simulator).
2. **Never invent validation rules in the harness.**
   A shim MUST NOT implement custom BIP-375, BIP-352, BIP-370, BIP-371, DLEQ proof, ECDH
   share, output-script derivation, sighash, or signature verification checks on behalf of an
   upstream project.
3. **Report upstream gaps honestly.**
   If an upstream validator does not check a rule (such as DLEQ proof verification or output
   script derivation) and therefore accepts an invalid vector, the shim MUST report `accept`
   and let the matrix show `fail`. Masking missing upstream checks with harness logic
   corrupts compliance reporting.
4. **Separate mechanical glue from protocol logic.**
   A shim MAY perform strictly mechanical tasks:
   - JSONL framing, base64/hex decoding, and incoming request commitment verification
     (`checked_psbt`).
   - Translating a declarative creation `manifest` into upstream constructor calls without
     inventing validation rules.
   - Process, venv, or simulator lifecycle management and hardware peripheral stubs matching
     the upstream project's own headless test harness.
   - Converting upstream refusal exceptions into `ProviderRejected` while preserving the
     upstream error text, and letting unexpected exceptions surface as `crashed`.
   - Mirroring a coordinator's PSBT combine on a hardware signer's intentionally trimmed
     export, only when documented explicitly and without altering conflicting fields.
5. **Report truthful revisions.**
   Every provider's `hello` response MUST report the exact `source_revision`, `version`, and
   `artifact_digest` of the code that actually executes inside the provider process. A
   provider MUST NOT silently run a different `.venv` package or stale Cargo pin while
   reporting the configured checkout's HEAD.

### Provider Honesty Audit (Current State)

Every provider module under `src/sp_interop/providers/` and its backing worker or binary was
audited against the rules above:

| Provider | Shim and Backing Code | Roles | Compliance Status | Audit Findings | Phase 1 / Follow-up Remediation |
|---|---|---|---|---|---|
| `embit` | `providers/embit.py` | `judge` | **Non-compliant (Critical)** | Calls upstream `SilentPaymentsPSBT.parse()` and `psbt.validate_sp()`, then runs ~130 lines of harness-invented validation (`_input_pubkey`, `_sum_points`, `_scan_key_failure`, `_sp_failure`, `_signature_failure`) covering point-at-infinity, unknown-map scan keys, ECDH share coverage, DLEQ proof verification, output-script recomputation, pre-script signing, sighash rules, and ECDSA/Schnorr signature verification. Also imports `embit` from `.venv` without verifying it matches the configured checkout. | **Phase 1:** Delete `_input_pubkey`, `_sum_points`, `_scan_key_failure`, `_sp_failure`, and `_signature_failure`. Delegate `_judge_psbt` strictly to `SilentPaymentsPSBT.parse()` and `psbt.validate_sp()`. **Phase 3:** Enforce that imported `embit.__file__` resolves inside the configured `embit` checkout. |
| `sparrow` | `providers/sparrow.py`, `sparrow-coordinator/.../Main.java` | `create`, `resolve` | **Non-compliant (Major)** | `sparrow.py` is thin, but `sparrow-coordinator/Main.java` implements ~100 lines of custom BIP-375/BIP-352 output derivation in `resolve()` (input key extraction, parity normalization, ECDH share summation, `BIP0352/SharedSecret` tagged hash, `tk` derivation, P2TR address computation, reflection to clear `modifiable`), plus custom share precondition and already-resolved output checks before calling Drongo's `psbt.validateSilentPayments()`. `create()` also uses reflection to set `modifiable = 0x03`. | **Phase 1:** Audit Drongo's upstream `PSBT` / `SilentPaymentUtils` API; replace harness-owned derivation math and precondition checks in `Main.java` with direct upstream Drongo calls, or remove unimplemented role claims (`resolve`) and expose Drongo's `validateSilentPayments` honestly rather than attributing harness Java math to Sparrow. |
| `seedsigner` | `providers/seedsigner.py`, `signer_worker.py` (`SeedSignerWorker`) | `resolve` | **Partial (Upstream Fidelity)** | No harness-invented validation rules, and catches `EmbitError` cleanly as `signer-refused`. However, `SeedSignerWorker` does not execute SeedSigner's own checkout code (`src/seedsigner/`); it imports `embit.silent_payments.SilentPaymentsPSBT` directly from the harness `.venv` and calls `psbt.sign_with(root)`. | **Phase 1:** Document explicitly that `seedsigner` currently exercises `embit.sign_with` only, or isolate execution against the `seedsigner` checkout's actual signing path (analogous to `_krux_worker.py`). **Phase 3:** Verify tested revision matches the `seedsigner` checkout. |
| `spdk` | `providers/spdk.py`, `spdk-coordinator/src/main.rs`, `spdk-cli/src/main.rs` | `create`, `resolve`, `finalize`, `extract`, `judge`, `receive` | **Partial (Precondition Guards and Revision Pin)** | `spdk.py` and `spdk-cli` delegate cleanly to `rust-psbt` (`Finalizer`, `extract_tx`) and `silentpayments` (`Receiver::scan_transaction`). However, `spdk-coordinator/src/main.rs` `resolve()` adds a harness precondition check for missing shares and a harness-side loop calling `psbt.derive_sp_output_scripts()` on already-resolved outputs before `client.commit_sp_outputs(psbt)`. `spdk-cli` also retains a MuSig2 `SkipSpOutputCheck` bypass. In addition, `Cargo.toml` pins `psbt` / `psbt-v2` git revisions independently of the local `spdk` checkout. | **Phase 1:** Remove the harness precondition guard and pre-commit output-script check in `spdk-coordinator/src/main.rs` so `resolve` delegates strictly to upstream `commit_sp_outputs`. **Phase 2:** Remove the MuSig2 `SkipSpOutputCheck` path when MuSig2 is parked. **Phase 3:** Build with managed Cargo patches against the configured `spdk` / `rust-psbt` checkout and report truthful compiled revisions. |
| `btclib` | `providers/btclib.py`, `btclib_coordinator.py`, `signer_worker.py` (`BtclibWorker`) | `create`, `contribute`, `resolve`, `sign`, `finalize`, `extract`, `judge`, `receive` | **Partial (Minor Precondition Guard)** | `btclib.py` (`judge`, `finalize`, `extract`, `scan`) delegates strictly to `btclib_wallet` (`Psbt.parse`, `bip375.assert_as_valid`, `finalize`, `extract_tx`, `scan_transaction_outputs`). `BtclibWorker` composes upstream `btclib_wallet` primitives (`eligible_pub_keys`, `set_global_share`, `set_input_share`, `set_output_scripts`, `sign`) without adding custom validation. Only `btclib_coordinator.resolve_psbt` has a 5-line harness precondition check (`missing external hardware ECDH shares`) before calling `set_output_scripts(psbt)`. | **Phase 1:** Remove the harness precondition check in `btclib_coordinator.resolve_psbt` so upstream `set_output_scripts(psbt)` and `psbt.assert_valid()` decide rejection natively. |
| `caravan` | `providers/caravan.py`, `caravan_validate.cjs`, `caravan_coordinator.cjs` | `create`, `resolve`, `judge` | **Compliant (Documented Glue)** | `caravan_validate.cjs` calls `new PsbtV2(bytes)` directly. `caravan_coordinator.cjs` `resolve` calls upstream `hasCompleteECDHCoverage()` and `computeSilentPaymentOutputScripts()`. `create` writes BIP32 root-path (`0x06`) and BIP-371 taproot keys (`0x16`, `0x17`) directly into `psbt.inputMaps` because `@caravan/psbt`'s builder lacks setters, then re-validates through `new PsbtV2(...)`. Zero harness-invented validation rules. | **Phase 1:** Keep as compliant; retain the documented manifest-serialization workaround comment in `caravan_coordinator.cjs` and remove it if upstream `@caravan/psbt` adds BIP-371 builder setters. |
| `krux` | `providers/krux.py`, `providers/_krux_worker.py` | `contribute`, `resolve`, `sign` | **Compliant (Documented Glue)** | Runs upstream Krux `PSBTSigner(wallet, psbt, FORMAT_NONE)` and `signer.sign()` in an isolated `python -I -S` subprocess against Krux's checkout and vendored `embit`, stubbing hardware peripherals like Krux's own test suite. `krux.py` combines Krux's trimmed export with the input PSBT (and strips an auto-added zero fallback locktime when absent on input), leaving any conflicting field edits untouched for the engine to report. Zero custom validation rules. | **Phase 1:** No validation remediation needed; keep documented export-combine behavior. |
| `bip375-reference` | `providers/bip375_reference.py` | `judge` | **Compliant** | Imports and runs upstream `validate_bip375_psbt` from `bip-0375/validator/validate_psbt.py` or `bip-0375/test_runner.py` (with `_sequential_checks()` calling upstream's four check functions in order on older `bips` commits). Zero custom validation rules. | **Phase 1:** No remediation needed. |
| `coldcard` | `providers/coldcard.py`, `coldcard_psbt_worker.py` | `contribute`, `resolve`, `sign`, `spend` | **Compliant** | Uploads raw PSBT bytes to the headless MicroPython Coldcard simulator via `ckcc-protocol`, approves signing, and returns the simulator's output unchanged. Zero custom validation rules. | **Phase 1:** No validation remediation needed. (Separate reliability cleanup: preserve worker error codes so simulator crashes are distinguished from device refusals.) |
| `jade` | `providers/jade.py`, `jade_worker.py` | `contribute`, `resolve`, `sign`, `spend` | **Compliant** | Calls `jade.sign_psbt(network, raw_psbt)` against a native Jade QEMU instance and returns the signed PSBT unchanged. Zero custom validation rules. | **Phase 1:** No validation remediation needed. (Separate reliability cleanup: preserve worker error codes so QEMU crashes are distinguished from device refusals.) |
| `tx-verify` | `providers/tx_verify.py`, `tx-verify/src/main.rs` | `judge` (`final-tx`) | **Compliant** | Calls `bitcoinconsensus::verify_with_flags(..., VERIFY_ALL_PRE_TAPROOT \| VERIFY_TAPROOT)` on the extracted raw transaction and prevouts. Ground-truth consensus verifier; zero custom rules. | **Phase 1:** No remediation needed. |
| `psbtlab-*` | `providers/psbtlab.py` | `judge` (opt-in) | **Compliant (Minor Policy Coupling)** | Bridges `psbt-lab.adapter/0.2` operations (`native-parse`, `inspect`, `roundtrip`, `extract`) and checks roundtrip fidelity via `semantic_diff`. Couples reason strings to harness `KNOWN_FINDINGS` / `LIBWALLY_UNRESOLVED` labels from `bip375_interop.interop_lab`. | **Phase 1/2:** Keep roundtrip diff check (checks adapter fidelity, not BIP-375 semantics); move known-finding label classification out of `psbtlab.py` into `findings.yaml` rules when `bip375_interop` is retired in Phase 2. |

---

## 6. Optional Ecosystem Bridge (`psbt-spec`)

`psbt-spec` is an optional, non-authoritative plugin (Phase 5), never a required dependency
or ground-truth oracle:

- When `psbt-spec` is installed and configured (`providers/psbt-spec.yaml`), it can vote as
  a standard `judge` provider and populate optional `rule_ids` arrays (`GEN-*`, `ROLE-*`) on
  `VectorMatrix` rows/cells and `InteropRun` votes/findings.
- When `psbt-spec` is absent, all workflows run normally and `rule_ids` arrays default to
  `[]`.
- Disagreements between `psbt-spec`, `bip375-reference`, real implementations, and consensus
  ground truth (`tx-verify` + BIP-352 scanners) are reported like any other judge split so
  `sp-interop` can also catch bugs in `psbt-spec` itself.
