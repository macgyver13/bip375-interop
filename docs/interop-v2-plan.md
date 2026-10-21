# Silent Payments interop v2: role-based coordinator, signer, verify, finalize harness

Status, 2026-10-21: M0 to M4 built on branch `interop-v2` (worktree `bip375-interop-v2`),
based on `wallet-coordinator`. M5 (realism tier) and M6 (retire old modes, Bitcoin Core,
MuSig2-SP) are not started. Interfaces are fixed in `docs/interop-v2-design.md`.

Open items:
- Unmatched findings left on purpose (real, need upstream triage): Caravan accepts invalid
  vectors 06, 14, 15, 16; SPDK accepts invalid 04 and 21; btclib rejects valid-10 (derives a
  different output script).
- Jade is untested end to end (QEMU flash image not built on this machine).
- `init --kit` needs `bip375-reference` pinned in a baseline lock (pinning is a manual decision).
- BIP-376 spends create plain outputs only; spending to a silent payment output needs the
  contribute and resolve rounds for the spend input.
- The GUI screens are covered by render tests only; nobody has looked at them on screen.

## Goal

Make it cheap to answer one question for any BIP-375 / BIP-376 project in the
ecosystem: does it interoperate with every other project in every role it claims,
through to a valid transaction the receiver finds, and where exactly do implementations disagree?

Principles:

1. **Realistic lifecycle.** Every end-to-end case runs the whole path: coordinator
   creates, signers contribute and sign, someone finalizes and extracts, the transaction is
   checked against consensus script rules, independent receivers find the output, and
   (BIP-376) the found output is spent again. By default this runs offline against
   consistent synthetic prevouts; a regtest `bitcoind` backend is an option, not a
   requirement.
2. **Roles, not scenarios.** Implementations declare which BIP-174/370/375 roles they can
   play. Cases are generated from those capabilities instead of hand-written per
   combination.
3. **Cross-checking, not a single oracle.** The BIP-375 reference validator is not yet
   reviewed or accepted, so it is one judge among several. At each hop every capable judge
   votes; disagreement is the headline finding. Ground truth for the final transaction is
   script verification plus independent receiver scans (and mempool acceptance when the
   regtest backend is on), which no PSBT validator can replace.
4. **Any provider can fill any role it claims.** A case focuses on one provider under
   test; the other roles are filled from whatever installed providers claim them (the
   baseline kit at minimum). Every hop in the report names the provider that played it,
   so a result is always attributable.
5. **Reproducible.** Pinned checkouts, deterministic prevouts, and seeded generation.
   Every failing case replays from its seed.

## Decisions (from review, 2026-10-20)

| Topic | Decision |
|---|---|
| Relation to existing code | New core package in this repo beside the old one. Port proven pieces in, retire old modes at coverage parity. |
| Wallet-coordinator branch | Merge to main first, then build on it. Its coordinator helpers are the first coordinator role providers. |
| Correctness | Cross-implementation agreement per hop now; reference validator is one judge. Offline script verification and receiver scans are the final ground truth; bitcoind acceptance is added when the regtest backend is on. |
| Chain | Optional. Offline prevout backend by default; `--chain regtest` for mempool acceptance, mining and real funding. |
| Role filling | Not strict. Any installed provider may fill a role it claims, the kit included; the report names the provider at every hop. |
| Matrix | Pairwise for gating after a code change; seeded fuzz for broader random samples. |
| Receivers | SPDK / rust-silentpayments and btclib-wallet. |
| Transport | Both, per tier: direct worker paths in the matrix, native transports in a realism tier. |
| Gate budget | About 10 minutes for the changed project. |
| Verdicts | Per-hop agreement matrix plus final-transaction results. Drop `evidence` / `interop-only` / `not-evidence`. |
| GUI | Kept in step with each milestone. Keeps the current app's look: eframe/egui's default dark visuals, no custom theme. |
| Newcomers | A small, software-only baseline kit that covers every role, so one project plus the kit is a useful run. The kit is the default partner set, not an oracle. |
| psbt-interop-lab | Bridge and match. A generic shim runs any psbt-lab adapter as a v2 judge; v2's own worker contract uses psbt-lab's envelope and `hello` shape so converging later is a rename. Devices are not exported to psbt-lab. |
| First milestone scope | BIP-375 sends and BIP-376 spends. MuSig2-SP and Bitcoin Core follow. |

## What exists and what carries over

Reviewed: main harness on `btclib` (39c4933) and `wallet-coordinator` (5465418).

| Piece | Today | In v2 |
|---|---|---|
| `worker.py` `WorkerClient` | Persistent JSON-lines worker, process-group lifecycle | Keep the process lifecycle. Messages move to the matched envelope (see Provider contract). |
| `jade_worker.py`, `coldcard_psbt_worker.py`, `signer_worker.py` | Device and library signers | Keep. Move to the matched envelope and add a `reset` operation so emulators stay warm across cases. |
| `psbt_maps.py` | PSBTv2 parser, strict additive merge, semantic diff | Keep. Becomes a harness invariant on every hop, not a judge. |
| `engine.py` phase contract | Owned-input and per-phase field checks | Keep the checks; move them into the hop invariant layer. |
| Checkout pinning (`checkouts`, `fetch`, `build`, `preflight`, `comparison`, `interop.lock`) | Works | Keep unchanged. |
| Coordinator helpers (branch): `spdk-coordinator`, `sparrow-coordinator`, `caravan_coordinator.cjs`, `btclib_coordinator.py` | Create, resolve, finalize per library | Keep as coordinator role providers. |
| Validators: `caravan_validate.cjs`, `spdk-cli`, `btclib_validate.py`, `interop_lab.py` | Post-run snapshot checks | Become hop judges. |
| `verification.py` (embit) | The harness's own oracle | Split: intent binding becomes a harness invariant; embit crypto checks become one judge. |
| `fixtures.py` synthetic UTXOs (`0102...` txids) | Inconsistent: no parent tx behind the txid | Replaced by the prevout backends (offline or regtest). |
| `run`, `run-generated`, `run-coordinator`, `check`, `musig2-regtest.sh` | Five entry points | Replaced by `gate`, `fuzz`, `replay`, `vectors`. Old modes removed at parity. |
| ~40 scenario YAMLs | One file per combination | Converted to pinned cases (a generated spec with a fixed seed) for parity, then mostly superseded by the matrix. |
| Scope labels, `expectations.yaml` per scenario | Scenario-keyed | Replaced by finding rules keyed on judge, role and reason (see Reporting). |
| `interop_lab_allowed_findings` | Allowlist | Model for the new finding rules. |
| Rust GUI | Drives CLI, reads report JSON | Kept; reads the new report schema. |

## Architecture

```
            capability manifests          pinned checkouts
                     |                          |
                     v                          v
  seed --> case generator (pairwise | fuzz | pinned | vector) --> case spec
                                                                   |
          prevout backend (offline default | regtest) <-------------+
          returns non_witness_utxo + witness_utxo per input         |
                                                                   v
   hop 1 create (coordinator) -> hop 2..n contribute / resolve / sign (signers)
   -> hop resolve (coordinator) -> hop finalize -> hop extract
        each hop: harness invariants (strict merge, phase contract, intent)
                  + every capable judge votes accept/reject+reason
                                                                   |
                                                                   v
   ground truth: script verification of the extracted tx
                 [regtest: testmempoolaccept -> broadcast -> mine]
                 -> each receiver scans the tx -> expected outputs found
                 -> (BIP-376) found output feeds a spend case
                                                                   |
                                                                   v
                     report: hop x judge matrix + final-tx verdicts
```

### Roles and capability manifests

Roles follow the BIPs: `create` (Creator+Constructor+Updater), `contribute` (ECDH share
and DLEQ), `resolve` (compute output scripts), `sign`, `finalize`, `extract`, `judge`
(parse and validate a snapshot), `receive` (scan a transaction), and `spend-sp` (BIP-376 signer).

Each provider ships a small manifest: roles, supported input types, sighash values,
contribution modes (global, per-input), BIP-376 support, co-ownership support, network
constraints, and how it is reached (worker, CLI, in-process). Known limits live here, not
in prose: SeedSigner cannot co-own a plain BIP-375 send; btclib has no BIP-376; Caravan
and Sparrow delegate finalization; embit has no receiver scanner.

Initial providers:

| Provider | Roles |
|---|---|
| Coldcard sim | contribute, resolve, sign, spend-sp |
| Jade QEMU | contribute, resolve, sign, spend-sp |
| SeedSigner | contribute, resolve, sign (sole owner), spend-sp |
| btclib-wallet | create, contribute, resolve, sign, finalize, extract, judge, receive |
| SPDK / rust-psbt | create, resolve, finalize, extract, judge, receive |
| Caravan / @caravan/psbt | create, resolve, judge |
| Sparrow / Drongo | create, resolve |
| embit | judge |
| BIP-375 reference validator | judge |
| psbt-interop-lab adapters via the bridge (Bitcoin Core 31.1, BDK, bitcoinjs, btcsuite, rust-bitcoin, rust-psbt-v2, libwally, Rust and Scure MuSig2) | judge: parse, inspect, roundtrip, finalize, extract, and later `musig2-aggregate` |
| Bitcoin Core (later) | judge via `decodepsbt` on the bip375 branch; more roles when wallet support lands |

Role claims are verified, not trusted: Tier 0 exercises each claimed role first, and a
claim that fails there is reported as a finding.

### Prevout backends

Both backends fund the same input addresses, derived from the participants' published
test seeds (the harness seeds plus the two BIP-375 vector wallets), and give every input a
`non_witness_utxo` whose txid and output match its `witness_utxo`.

- **Offline (default).** Builds a deterministic parent transaction per case paying each
  input address, so prevouts are internally consistent with no node. Final checks:
  each extractor's own script verification plus one offline consensus script verifier
  (for example rust-bitcoin with its `bitcoinconsensus` feature), then each receiver scans
  the extracted transaction with its prevouts. A BIP-376 spend uses the extracted
  transaction itself as the parent, so spendability needs no node either.
- **Regtest (`--chain regtest`).** One `bitcoind` per batch, pinned release, isolated
  datadir, fixed mining key, coinbase matured once, then `sendtoaddress` per input. Adds
  `testmempoolaccept`, `sendrawtransaction` and `generatetoaddress 1` before the receivers
  scan, and exercises policy rules (standardness, fees) the offline check skips.

Use regtest for release runs, a sample of nightly fuzz, and anything that hits a policy
question; the gate and most fuzz stay offline.

### Provider contract and the psbt-interop-lab bridge

**Matched envelope.** v2 workers speak JSON lines using psbt-lab's `psbt-lab.adapter/0.2`
field names: requests carry `protocol`, `id`, `operation`, `payload`; responses carry
`status` (`ok`, `unsupported`, `rejected`, `crashed`, `timeout`), `output` or `error`, and
`implementation` (name, version, source revision, artifact digest). `hello` returns the
same capability shape (operations, roles, PSBT versions, script types, per-operation
script types, features). The protocol string is v2's own (`sp-interop.provider/0.1`)
until psbt-lab accepts the Silent Payment step operations; then it becomes a rename.

v2-only operations, named so they could be proposed upstream: `sp-contribute` (ECDH share
and DLEQ for owned inputs), `sp-resolve` (compute output scripts), `sp-sign`, `reset`
(load a seed, keep the process warm), `scan` (receiver), and `judge` (validate a stage and
return a vote with a reason). Signing requests carry a run-scoped commitment to the case's
unsigned transaction, modeled on psbt-lab's `fixture-commitment-sha256`, and a worker
refuses anything that does not match.

**Bridge.** One generic shim reads a psbt-lab adapter manifest, starts each adapter,
negotiates `hello`, and maps its operations onto v2 roles:

| psbt-lab operation | v2 use |
|---|---|
| `native-parse`, `inspect` | judge vote on every PSBTv2 stage the adapter declares |
| `roundtrip` | judge vote: a field changed or dropped is a reject with that field as the reason |
| `finalize`, `finalize-inputs`, `extract` | judge on the final stages; output compared with the case's extractor |
| `musig2-aggregate` | MuSig2-SP aggregation judge (M6) |
| `sign`, `silent-payment-*` | not used: psbt-lab signing is restricted to its own fixtures and test key |

Adapter identity and revision go into the report like any pinned checkout. psbt-lab's
adapters ship as Docker images, so the bridge is optional in the gate and required only
for release runs and the published matrix; a missing Docker runtime marks those judges
`n/a` and lists them as a coverage gap.

Not done: exporting v2's device workers as psbt-lab adapters. psbt-lab signs only its
own PSBTv0 fixtures under a raw test key that the devices cannot load, so the devices
would contribute parse checks only.

### Hops, invariants and judges

A hop is one role invocation that produces a PSBT (or a transaction). After each hop:

- **Invariants** (harness, must hold, fail the case): strict additive merge, phase contract
  naming the signer, intent binding against the case spec (prevouts, amounts, recipients,
  sequence, sighash, origins), no premature signatures.
- **Judges** (vote, never fail the case alone): every provider with the `judge` role that
  can handle that stage parses and validates it and returns `accept`, `reject` with a
  reason, or `n/a`. Unanimity is quiet. Any split is a finding attributed to the hop.

### Case generation

A case spec lists: coordinator, finalizer, extractor, signer set with input ownership,
resolver, contribution mode, input types and counts, sighash per input, outputs (SP
recipients, labeled recipient, several outputs to one scan key, plain change, SP change),
signer order, and for BIP-376 the spent SP outputs. A constraint filter drops specs no
manifest can satisfy.

- **Pairwise:** a covering array so every pair of dimension values appears at least once.
  Restricted to rows that include the changed project for the gate.
- **Seeded fuzz:** a seed draws a spec; failures are shrunk (drop signers, inputs,
  outputs while the failure persists) and can be promoted to a pinned case.
- **Pinned:** a spec plus seed in `cases/`, used for regressions and the old scenarios.
- **Vector:** BIP-375 test vectors and workflow steps (Tier 0).

### Tiers

| Tier | What | Prevouts | Budget |
|---|---|---|---|
| 0 Vectors | Each provider x claimed role against BIP-375 v1.3.1 workflow steps (17) and invalid vectors (31); judges vote on all 54 vectors | No | Seconds to a few minutes |
| 1 Gate | Tier 0 for the changed provider, then its pairwise rows, full lifecycle | Offline (regtest optional) | About 10 minutes |
| 2 Fuzz | Seeded random specs across all providers, time-boxed, nightly or on demand | Offline; regtest for a sample | Configurable |
| 3 Realism | Native transports (UR/QR for SeedSigner, SD-card file path for Coldcard) and guided physical devices on a small curated set | Either | Manual |

Coldcard (ckcc over the simulator socket) and Jade (JadeAPI over QEMU TCP) already use
their native host protocols in Tiers 1 and 2. Tier 3 adds the air-gapped paths.

The 10 minute gate depends on a warm device pool: start each emulator once per batch and
reset its seed between cases, instead of one boot per case.

### Getting started with one or two projects

Most users will have their own project and maybe one partner, not the full set of 15.
The tool has to be useful at that size.

**Baseline kit.** The smallest set that covers every role with at least two independent
implementations, with no emulators and no firmware toolchains:

| Kit member | Roles it covers | Why it is in the kit |
|---|---|---|
| btclib-wallet | create, contribute, resolve, sign, finalize, extract, judge, receive | Every role in one pure-Python package, so it can partner any project in any role |
| SPDK / rust-psbt | create, resolve, finalize, extract, judge, receive | Independent second stack (Rust), so a single disagreement is attributable |
| BIP-375 reference validator | judge | Pure Python with vendored deps; zero build |

Three judges means a split has a majority side to report. The kit is the same in every
baseline profile and ships as one container image target (reusing `images/Dockerfile`)
plus `sp-interop init --kit`, which fetches and builds only these pinned checkouts.

**Ladder.** Each level adds one thing and is useful on its own:

| Level | Needs | Answers |
|---|---|---|
| 0 Conformance | Their project and the reference validator | Does my implementation pass the BIP-375 vectors in the roles I claim? |
| 1 Kit | Their project and the kit | Do I interoperate with two independent stacks, in every role, through to a valid transaction the receivers find? |
| 2 Partners | Plus any providers they already have (another wallet, one device emulator) | Pairwise rows restricted to installed providers |
| 3 Published | Nothing more | How do my results compare with the maintainer's full matrix? |

**Adding a project.** A provider is a manifest plus a thin adapter speaking the provider
contract above. A project that already has a psbt-lab adapter joins as a judge through
the bridge with no new code; implementing `sp-contribute`, `sp-resolve` and `sp-sign` is
what makes it a full participant.
`sp-interop provider-check <manifest>` runs Level 0 against it and tells the author which
claimed roles hold.

**Missing providers.** The generator only draws from installed providers. Every report
lists what it could not cover and which provider would close the gap, so a short run is
honest about its reach.

**Published matrix.** The maintainer's full run (all providers, pinned seeds) is published
per baseline as report JSON. Pinned and pairwise cases have stable ids, so a newcomer's
Level 1 run diffs against it directly: same case, same kit partners, their project in
place of another provider. That gives them comparison against Coldcard, Jade and the rest
without building any of them.

### Reporting

Report JSON (stable schema, GUI reads it) per case: the spec and seed, checkout revisions,
artifacts per hop, the hop x judge matrix, invariant results, and final-transaction verdicts
(`script-valid`, each receiver's `found` / `missed`, `spent` for BIP-376, plus
`mempool-accepted` and `mined` when the regtest backend ran). The report records which
backend ran.
An HTML view renders the same data.

Finding classes: `judge-split`, `all-judges-reject`, `provider-error`, `invariant-violation`,
`consensus-reject`, `receiver-miss`, `spend-fail`.

Expectations become finding rules, because generated cases have no stable names. A rule
matches on class, provider, role, and a reason pattern, and carries a status (`known`,
`upstream-reported`, `wontfix`) and a reference. Example: btclib rejects SIGHASH_DEFAULT
with an SP output (pre-0.1.4 rule). Exit codes keep today's meaning: 0 when every finding
matches a rule, 1 for an unmatched finding or a changed rule outcome, 2 for setup failure.

### GUI workflow

Mockup: https://claude.ai/artifact/Ea4wCfiePjuksgGb2FJv4B (sample data), drawn in egui's
default dark palette so it matches the existing app. Six screens, plus a seventh showing a
MuSig2-SP case (rounds grouped, MuSig2 aggregation judges) for M6:

1. **Providers.** Onboarding ladder (Levels 0 to 3 and what is ready), every provider's
   claimed roles, kit membership, and build status against the lock.
2. **New run.** Mode (Vectors, Gate, Fuzz, Replay), provider under test, prevouts
   (Offline or Regtest), budget or seed, a preview of generated cases showing which roles
   the kit fills, and the coverage gaps for the installed set.
3. **Live run.** Case list with status, the current case's hops with the provider at each,
   the judge votes on the active hop, and the stage log.
4. **Case detail.** Hop x judge matrix, the split explained with each judge's reason and
   the hop it is attributed to, final-transaction verdicts, artifacts, replay buttons.
5. **Findings.** Unmatched versus rule-matched findings; shrink, promote to a pinned case,
   or record a finding rule.
6. **Compare.** The run against a published matrix: provider x role outcomes and the cases
   whose outcome differs from the provider that held that slot in the published run.

Each milestone ships its screens: M1 Case detail, M2 Providers and the Vectors mode,
M3 New run, Live run, Findings and Compare, M4 Fuzz and Replay.

## Milestones

### M0. Land the branch and scaffold

- Merge `wallet-coordinator` into main. Its release-evidence item (Docker storage, four
  cases through Interop Lab) stays open and moves to M3, where it becomes judge votes.
- New package `src/sp_interop/` with its own CLI entry point, the role and manifest model,
  the case spec schema, and the report schema. No behavior yet.

Acceptance: `pytest -q` green on main with both packages; manifest and spec schemas
validated by unit tests.

### M1. One real lifecycle

- Offline prevout backend and offline script verifier.
- Regtest backend, only far enough to confirm the offline verdicts match a node.
- btclib coordinator, Coldcard signer, SPDK finalize and extract, all judges on every hop,
  SPDK and btclib receivers.
- Report JSON and HTML; GUI reads the new report.

Acceptance: one case ends `script-valid` with the expected SP output `found` by both
receivers offline, and the same case ends `mined` with `--chain regtest`;
a deliberately corrupted signature fails at the hop invariant and names the signer.

### M2. Tier 0 vectors

- Replay each workflow step against each provider that claims that step's role; compare
  the result semantically with the vector's expected PSBT (taproot signatures use aux
  randomness, so compare by verification, not bytes).
- Every judge votes on every valid and invalid vector; report the agreement matrix.
- The vector wallets are loaded onto the devices for this tier.

- The provider contract (matched envelope, `hello`, v2 operations, signing commitment) and
  `sp-interop provider-check <manifest>`.

Acceptance: `sp-interop vectors` produces the matrix for all providers; disagreements
appear as `judge-split` findings, not crashes.

### M3. Full provider set and the gate

- Port the remaining coordinators (SPDK, Caravan, Sparrow), signers (Jade, SeedSigner,
  btclib), and judges (Caravan, embit, reference validator).
- The psbt-interop-lab bridge shim, replacing today's `interop_lab.py` stage.
- Warm device pool with `reset(seed)`.
- Constraint filter, pairwise generator, `sp-interop gate --project X`.
- Finding rules seeded from today's `expectations.yaml` and Interop Lab allowlist.
- Baseline kit: `sp-interop init --kit`, the kit container target, the coverage-gap
  section in reports, and the published full-matrix report per baseline.
- Convert the bip375 and bip376 scenario YAMLs to pinned cases.
- GUI: gate run with progress and the hop x judge view.

Acceptance: the gate for any single provider finishes in about 10 minutes; every old
bip375 and bip376 scenario has a pinned case with the same or better outcome.
On a clean machine with only the kit plus one project, `init --kit` and a Level 1 run
complete without any device toolchain, and the report diffs against the published matrix.

### M4. Fuzz and BIP-376 spendability

- `sp-interop fuzz --seed S --budget T`, shrinking, `promote`.
- Regtest backend for release runs and a configurable sample of fuzz cases.
- Received outputs from send cases feed BIP-376 spend cases (spendability check), and
  BIP-376 dimensions join the matrix.
- GUI: fuzz runs, seed replay, promote.

Acceptance: a planted fault (a judge patched to reject one sighash) is found by fuzz,
shrunk to a minimal spec, and replays from its seed.

### M5. Realism tier

- UR/QR transport for SeedSigner, SD-card file handoff for Coldcard, guided physical-device
  runs reusing the same case specs.

Acceptance: a curated case passes over the native transport and its report marks the
transport used per hop.

### M6. Retire, then extend

- Remove the old `run`, `run-generated`, `run-coordinator`, `check` modes and
  `musig2-regtest.sh` once M3 parity holds (MuSig2 stays on the old path until ported).
- Bitcoin Core: `decodepsbt` judge on the bip375 branch first (stock Core 31.1 is already a
  judge through the bridge for non-SP checks); coordinator, signer and
  finalizer roles as its wallet support lands.
- MuSig2-SP on the role engine (silent-pay as coordinator, aggregation as a hop, psbt-lab's
  Rust and Scure MuSig2 adapters as aggregation judges through the bridge). Blaming one
  participant for a bad partial signature needs a partial-verify operation psbt-lab does
  not have yet. FROST-SP slot reserved.

## Risks and open items

- The offline check covers consensus script rules, not mempool policy. A policy-only
  failure (non-standard output, low fee) shows up only on regtest runs.
- The Coldcard simulator hard-codes testnet (XTN). Regtest prevouts should sign fine since
  coin type and PSBT content match, but confirm in M1.
- psbt-lab is maintained externally and its protocol is pre-1.0. Pin the version in the
  lock like any checkout; the bridge is one module, so a protocol change touches one place.
- Judges disagree on unresolved PSBTs today (libwally rejects a missing `PSBT_OUT_SCRIPT`).
  Finding rules must exist before the first matrix run or every report is noise.
- Pairwise rows grow with each new provider. If the gate exceeds its budget, cap by
  restricting the changed provider's partner set and push the rest to fuzz.
- Determinism: funding is deterministic, but SP output order is shuffled by some
  coordinators and taproot signatures use aux randomness. Compare semantically.
