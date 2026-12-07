# Evolution Principles and Roadmap

This document defines the target principles, ecosystem boundaries, and phased roadmap for
evolving `bip375-interop` (`sp-interop`) into a focused, question-first tool for both humans
and coding agents working on BIP-375 and BIP-376 implementations and test vectors.

## 1. Purpose and Ecosystem Boundaries

Three sibling tools cover distinct questions in the Silent Payments ecosystem. Keeping their
boundaries explicit prevents duplication and keeps each tool sharp.

| Tool | Primary Question | Unit of Evaluation |
|---|---|---|
| `psbt-spec` | What does the PSBT specification require, and which rule ID (`GEN-*`, `ROLE-*`) does a PSBT or implementation violate? | Normative spec rulebook and agent reference. |
| `silentwitness` | If a malicious host feeds a hardware signer an adversarial PSBT, can it steal, lock, or misdirect funds? | Single-signer adversarial security, paired controls, screen verification, and adversarial PSBT fuzzing. |
| `bip375-interop` (`sp-interop`) | Across live ecosystem projects (coordinators, libraries, hardware signers): (1) how does every project behave on a vector set or spec change, and (2) do real implementations actually interoperate end to end? | Ecosystem vector compliance/impact matrices and multi-party role chaining through consensus verification, receiver scanning, and BIP-376 spending. |

### Why Both Vectors and Interop Matter

- **Test vectors** verify known, specified requirements on static snapshots.
- **Live interop** catches underspecified assumptions and emergent incompatibilities between real
  implementations (sighash defaults, modifiable flags, finalized-input pruning, field
  encoding). Every interop discovery feeds back into new BIP-375 test vectors or spec PRs.
- **Developer validation** (testing one changing project against vectors and partners) and
  **coordinator evaluation** (testing a changing vector set across all projects) are two slices
  of the same matrix, not separate tools.

### Fuzzing Boundary

- **Adversarial single-signer PSBT mutation fuzzing** belongs in `silentwitness`.
- **Combinatorial multi-party differential fuzzing** (random transaction graphs across
  Coordinator, Signers, Finalizer, and Receivers, with shrinking to a minimal reproducer)
  stays in `bip375-interop` as a secondary CLI capability, kept out of primary UI chrome.

## 2. Core Principles

Every refactor, CLI command, provider shim, and UI screen must adhere to these six principles:

1. **One engine, two equal interfaces (Human UI and Agent CLI/JSON).**
   Every workflow exposed in the desktop UI runs the exact same typed Python command and
   produces the exact same structured JSON contract that agents consume. No UI-only logic, no
   CLI-only workflows, and no ad-hoc glue scripts.
2. **Honest, thin provider shims.**
   A provider shim invokes only what the upstream project actually implements (its parser,
   validator, coordinator, signer, or simulator). The harness must never implement custom
   BIP-375 validation rules inside a provider shim (such as hand-rolled checks in
   `providers/embit.py`).
3. **One unified Vector x Project evaluation model.**
   Every vector file is evaluated through one task-driven dispatcher that maps each vector to
   every capable project (judges, coordinators, signers, finalizers, extractors) and emits a
   single normalized `Vector x Project` matrix (`pass`, `fail`, `differs`, `unsupported`,
   `error`, plus exact reason). Comparing two vector revisions or two project revisions uses
   the same diff representation.
4. **Truthful revisions and zero-surgery builds.**
   Every run records the exact code revision that actually executed (never a mismatched Cargo
   pin or stale `.venv` install). Switching a repo revision, detecting a stale build, and
   rebuilding a provider must be first-class operations.
5. **Question-first UX in a clickable native desktop window.**
   The UI is organized around three concrete user questions rather than internal harness
   mechanics:
   - **Vectors:** Evaluate a vector set or diff two revisions across all or selected projects;
     filter the matrix, inspect failures, and copy a Markdown assessment.
   - **Interop:** Verify end-to-end compatibility for one project under test or a custom
     Coordinator -> Signer(s) -> Finalizer/Extractor -> Receiver chain (plus optional BIP-376
     spend).
   - **Projects:** See health, installed roles, live checkout vs tested revision, stale builds,
     branch/revision switching, and 1-click rebuilds.
   Delivered as a lean Python-backed local web UI wrapped in a clickable native desktop window
   (double-click icon, opens native window, cleans up on quit) rather than maintaining a
   separate 7k-line Rust `egui` frontend.
6. **Optional, non-authoritative ecosystem bridges.**
   `psbt-spec` is integrated only as an optional pluggable provider and rule-ID annotator,
   never as an unquestioned oracle or hard dependency. Vectors and real interop remain able to
   catch errors in `psbt-spec` itself. Findings can be exported as candidate BIP vector JSON or
   `silentwitness` test stubs.

### Scope Focus

- Active scope: **BIP-375** (collaborative Silent Payment sending) and **BIP-376** (spending
  Silent Payment outputs).
- Deferred scope: **MuSig2-SP** and **FROST** are parked on an archive tag/branch
  (`archive/v1-musig2`) and removed from the active branch until MuSig2 work resumes.

## 3. v1 Removal and MuSig2 Parking Inventory

Before removing v1, the current state is preserved on tag `archive/v1-musig2`.

| Disposition | Modules and Assets | Rationale |
|---|---|---|
| **Move into `sp_interop`** | `psbt_maps.py`, `errors.py`, `test_seeds.py`, `config.py`, `checkouts.py`, `stamp.py`, `fetch.py`, `build.py`, `comparison.py`, `worker.py`, device and coordinator adapters (`coldcard`, `jade`, `seedsigner`, `btclib`, `caravan`, `sparrow`, `spdk`), phase/merge invariant helpers | Proven low-level plumbing that `sp_interop` already relies on. Moving it eliminates the dual-package split. |
| **Park on `archive/v1-musig2`** | `scripts/musig2-regtest.sh`, `baseline-musig2/`, `scenarios/musig2-*.{yaml,psbt}`, `adapters/bitsaga.py`, `treasury.py`, `scenarios/frost-sp-reserved.yaml` | Paused MuSig2-SP/FROST development; recoverable cleanly when needed. |
| **Retire** | `bip375-interop` CLI (`check`, `run`, `run-generated`, `run-coordinator`, `coordinator-list`, `coordinator-setup`, `smoke`, `validate`, `plan`), `scenarios/*.yaml`, `expectations.yaml`, `batch.py`, `regression.py`, `fixtures.py`, `verification.py`, `gui/src/main.rs` v1 Regression and Coordinator views | Superseded by role-based providers, consistent prevout backends, and the unified Workflows/Matrix model. |

## 4. Phased Roadmap

Each phase ends with passing tests, clean git commits (no push), and a review against the
principles above before the next phase begins.

### Phase 0: Baseline Settlement, Archive Tag, and Canonical Contract

**Goals:**
1. Inspect and cleanly settle the uncommitted 1.2.0 vector work currently in the working tree
   (separating keeper fixes from temporary workarounds).
2. Create git tag `archive/v1-musig2` at the pre-refactor state so v1 and MuSig2 are preserved.
3. Author `docs/contract.md` defining:
   - The three canonical CLI/UI workflows (`vectors`, `interop`, `projects`),
   - The unified `VectorMatrix` and `InteropRun` JSON report schemas,
   - The thin-provider honesty contract (what a provider shim may and may not do).

**Exit criteria:** Clean working tree, `archive/v1-musig2` tag created, `pytest -q` green,
`docs/contract.md` reviewed and aligned with all six principles.

### Phase 1: Unified Vector Matrix and Honest Provider Shims

**Goals:**
1. Collapse the three fragmented vector execution paths (judges, `task_steps`, `workflows`) in
   `src/sp_interop/vectors.py` into a single task-driven dispatcher that evaluates every vector
   against every applicable provider and writes one unified `Vector x Project` matrix.
2. Unify `vectors`, `vector-impact`, and `consumer-test` around that single matrix and diff
   schema, supporting `--provider`, `--vectors <path|checkout@rev>`, `--spec <rev>`, and
   `--compare <path|checkout@rev|report>` cleanly.
3. Audit all provider shims and remove harness-owned validation logic:
   - Replace hand-rolled BIP-375 checks in `src/sp_interop/providers/embit.py` so it delegates
     strictly to upstream `embit` (or clearly separates upstream behavior from any missing
     upstream API).
   - Verify `bip375_reference.py`, `seedsigner.py`, `btclib.py`, `caravan.py`, `spdk.py`,
     `coldcard.py`, `jade.py`, `krux.py`, and `sparrow.py` do not invent validation rules.
4. Add a Markdown assessment exporter (`sp-interop vectors ... --markdown` / `sp-interop export`)
   producing concise compliance tables and change summaries ready for BIP PRs and issues.

**Exit criteria:** One unified `Vector x Project` matrix schema, zero harness-invented
validation in provider shims, Markdown exporter tested, full pytest suite green.

### Phase 2: Retire v1 Harness and Park MuSig2

**Goals:**
1. Internalize all shared low-level modules from `src/bip375_interop/` into `src/sp_interop/`
   (e.g., `sp_interop/core/` and `sp_interop/adapters/`).
2. Remove `src/bip375_interop/`, the `bip375-interop` console script entry point,
   `scenarios/`, `expectations.yaml`, `baseline-musig2/`, `scripts/musig2-regtest.sh`, and
   v1-only tests.
3. Simplify configuration to a single `interop.yaml` (removing multi-profile baseline
   complexity; revision comparisons use `checkout@rev` or saved report snapshots).
4. Expose clean `sp-interop interop` subcommands (covering single-project gate, custom chain /
   case run, replay, and optional secondary `fuzz`).

**Exit criteria:** `src/bip375_interop/` removed, `sp-interop` is the sole package and entry
point, all retained tests ported and green.

### Phase 3: Truthful Revisions, Stale-Build Detection, and Revision Discovery

**Goals:**
1. Guarantee truthful tested-revision reporting for every provider:
   - Fix `spdk` so testing a live `spdk` or `rust-psbt` checkout patches and builds against
     that checkout (via managed Cargo patch) and reports the exact compiled revision rather
     than a stale `Cargo.toml` pin.
   - Fix `embit` so the configured checkout path matches the imported Python package (no
     silent `.venv` mismatch).
2. Add unified project lifecycle commands under `sp-interop projects`:
   - `projects status` (installed state, roles, checkout tip, tested build revision, stale
     build indicator, dirty files),
   - `projects build <id>` (builds the provider and updates its build stamp),
   - `projects revisions <id>` (lists available git branches, tags, recent commits, PR refs,
     and `jj` bookmarks/changes for human dropdowns and agent discovery).
3. Support testing arbitrary `checkout@rev` targets across consumer projects as well as vector
   repositories (`bips`, `bip375-test-generator`).

**Exit criteria:** Every provider reports truthful tested revisions, stale builds are detected
and rebuildable with one command, revision discovery works on both git and `jj` repos.

### Phase 4: Question-First Native Desktop App (Local Web UI in Clickable Window)

**Goals:**
1. Build a lightweight Python HTTP + Server-Sent Events backend (`sp_interop/server.py`) that
   exposes the exact `vectors`, `interop`, and `projects` workflows and streams live run
   progress.
2. Build a clean, dependency-light web UI with three primary views:
   - **Vectors:** Source and comparison revision dropdowns (populated from `projects revisions`),
     project filter checkboxes, live run progress, interactive filterable `Vector x Project`
     matrix, cell inspector (PSBT, exact error, judge/rule notes), and 1-click Copy Markdown.
   - **Interop:** "Test one project" (pairwise gate) and "Custom chain" (pick Coordinator,
     Signers, Finalizer/Extractor, Receivers, optional BIP-376 spend), live hop progress, hop
     inspector with PSBT diffs and consensus/scan ground truth.
   - **Projects:** Live status table, actual vs checkout revision, stale-build badge with
     1-click Rebuild, revision switcher, and onboarding checklist for adding a new project.
3. Wrap the server + web UI in a clickable native macOS desktop window (a Swift `WKWebView`
   `.app` wrapper with no extra dependencies, launched by `sp-interop ui`) that starts the local server on
   launch and shuts it down cleanly on quit.
4. Remove the legacy 7.3k-line Rust `gui/` crate once the new app reaches parity across all
   three workflows.

**Exit criteria:** Double-clicking the app opens a responsive native window with all three
workflows working end to end, zero Rust `egui` duplication remaining, API and UI tests green.

### Phase 5: Ecosystem Bridges and Agent Ergonomics

**Goals:**
1. Add an optional `psbt-spec` provider (`providers/psbt-spec.yaml`) that votes as a judge and
   annotates matrix cells and interop findings with `GEN-*` / `ROLE-*` rule IDs when
   `psbt-spec` is installed locally (gracefully skipped when absent).
2. Add finding export helpers (`sp-interop export-finding`) to emit a minimal failing case as
   either a candidate BIP-375 test vector JSON entry or a `silentwitness` test case stub.
3. Update `.claude/skills/` and `.agents/skills/` documentation so agents use the clean
   3-command CLI + JSON contract directly without needing ad-hoc scripts.

**Exit criteria:** Optional `psbt-spec` annotations verified when installed and cleanly skipped
when absent, finding exporter tested, agent skills updated and verified.
