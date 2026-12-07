# Principles

The principles and ecosystem boundaries `bip375-interop` (`sp-interop`) is built to: a
focused, question-first tool for humans and coding agents working on BIP-375 and BIP-376
implementations and test vectors.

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
   (double-click icon, opens native window, cleans up on quit).
6. **Optional, non-authoritative ecosystem bridges.**
   `psbt-spec` is integrated only as an optional pluggable provider and rule-ID annotator,
   never as an unquestioned oracle or hard dependency. Vectors and real interop remain able to
   catch errors in `psbt-spec` itself. Findings can be exported as candidate BIP vector JSON.

### Scope Focus

- Active scope: **BIP-375** (collaborative Silent Payment sending) and **BIP-376** (spending
  Silent Payment outputs).
- Deferred scope: **MuSig2-SP** and **FROST** are parked on tag `archive/v1-musig2` until
  MuSig2 work resumes.

## 3. Open Items

- TODO: `interop export-finding --format silentwitness`. silentwitness defines cases in
  Python code and has no case file to import.
- TODO: decide what `vectors export --format bip-vector|silentwitness` should emit for a
  vector report.
- TODO: `ROLE-*` attribution from psbt-spec on interop hops (the judge sees only the
  snapshot, not the hop's input) and a build stamp for the psbt-spec binary.
- TODO: `vectors run --compare-provider` for devices: the old revision is checked out but
  not built.
- TODO: a container image with the Coldcard simulator and Jade QEMU; `images/Dockerfile`
  builds only the kit.
- TODO: run `seedsigner` from its own checkout instead of the harness venv's embit.
- TODO: move `psbtlab-*` known-behaviour labels from the shim into `findings.yaml`.
- TODO: pinned cases still pay pubkey-only `recipient-a` / `recipient-b`, so their receiver
  checks are `n/a`.
- TODO: the hop engine plans rounds through the `Scenario` model and `suites`
  (`legacy.py`), and the device worker protocol still carries a `musig2_sp` capability
  (`core/worker.py`, `adapters/signer_worker.py`).
- TODO: `--config baseline/interop.yaml init --kit` fails ("not in this profile:
  bip375-reference"): the baseline profile has no `bip375-reference` checkout, so
  `images/Dockerfile`'s kit build fails too.
