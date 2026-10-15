# Wallet Coordinator Plan for BIP-375 Interop

Implementation status: 2026-10-14. The four coordinator milestones and the GUI
workflow are implemented. All four planned cases completed against pinned
Coldcard/Jade firmware emulators, including independent finalization and raw
transaction extraction. Release evidence remains pending a successful Interop Lab
run: the local Docker container store returned an I/O error during the release
attempt. Successful lifecycle checks alone retain `not-evidence` scope.

## Role boundary and lifecycle

1. The harness derives public test-wallet metadata from the declared signer seeds
   and writes `coordinator.json`. The library helper creates the unsigned PSBTv2;
   the harness fixture builder does not create coordinator inputs.
2. Before starting signers, `bind_intent` checks exact input counts, display-order
   outpoints, amounts, wallet scripts, ordered recipient amounts and SP keys,
   modifiable flags, and absence of premature signatures, witnesses, or shares.
   `assert_created_inputs` also checks sequence, sighash, fingerprints, hardened
   paths, and Taproot origins/internal keys.
3. Existing firmware contribution and resolve-sign rounds produce the signatures
   and resolve outputs. Full cryptographic verification checks their shares,
   DLEQ proofs, signatures, and intended outputs before coordinator resolution.
4. The coordinator independently derives the output scripts from those external
   shares and confirms the signed transaction. Resolution may clear modifiable
   flags but cannot replace signer evidence or change the transaction.
5. SPDK/btclib optionally finalize and extract natively. Every coordinator case
   also uses a separate SPDK or btclib finalizer/extractor, verifies the extracted
   transaction matches the signed PSBT, and compares native/independent raw bytes
   when native extraction exists. Caravan/Sparrow delegate finalization.
6. Independent release validators check all signing-stage PSBT snapshots. Interop
   Lab checks those snapshots for release runs. Failed stages retain a manifest,
   diagnostics, and any already produced artifacts.

## Shared interface

`src/bip375_interop/adapters/base.py` defines `CoordinatorAdapter` with `backend`,
`role`, and these process-planning methods:

```python
plan_create(manifest_path: Path, out_path: Path) -> CommandPlan
plan_resolve(config_path: Path, in_path: Path, out_path: Path) -> CommandPlan
plan_finalize(config_path: Path, in_path: Path, out_path: Path) -> CommandPlan | None
```

`coordinator.py` prepares authoritative library manifests and checks preserved
metadata. Scenario YAML declares `coordinator` and `extractor`. Extractors must be
SPDK or btclib and must differ from the coordinator. Checkout revisions are
recorded in run manifests through the existing preflight mechanism.

## Implemented milestones

| Coordinator | Creation / resolution | Planned case | Independent extractor | Required independent validators |
|---|---|---|---|---|
| SPDK | Pinned rust-psbt constructor / `SpClient` | `bip375-spdk-coord-coldcard-single.yaml` | btclib | btclib, Caravan |
| btclib | `build_psbt`, PSBTv2 conversion / `set_output_scripts` | `bip375-btclib-coord-jade-single.yaml` | SPDK | SPDK, Caravan |
| Caravan | `PsbtV2` / `computeSilentPaymentOutputScripts` | `bip375-caravan-coord-coldcard-jade.yaml` | SPDK | SPDK, btclib |
| Sparrow | Pinned Drongo Java runner | `bip375-sparrow-coord-coldcard-single.yaml` | SPDK | SPDK, btclib |

All four require Interop Lab in addition to the table's validators for `evidence`.
A coordinator cannot count itself as an independent validator.

SPDK uses the pinned library's constructor primitives because `SpClient`'s coin
selection builder assumes BIP-376 wallet coins. The constructor supports ordinary
hardware wallet inputs and preserves declared input/output order and amounts
without implicit change or coin selection. Resolution still uses the pinned
wallet implementation, with an external-share precondition and an explicit check
of already resolved outputs.

The shared test-wallet manifest supports P2WPKH and key-path P2TR inputs on regtest,
BIP84/BIP86 hardened derivations, and ordered silent-payment/plain outputs. The
four acceptance cases use P2WPKH inputs. Helpers preserve origins, sequence,
sighash, and exact prevouts. Test amounts determine the fee; no extra outputs may
be introduced. Sparrow fetch initializes pinned Drongo/Lark submodules with
absolute URLs, and its clean Gradle jar build schedules runtime dependencies.

Finalized PSBTs and raw transactions live under `extraction/`. They are verified
by the independent extractor. Signing-stage validators and Interop Lab consume
root PSBT snapshots through `final.psbt`, which retains signer metadata. The
pinned Caravan parser rejects the post-finalization form after metadata pruning;
its structural parser is not used to claim independent witness verification.

## CLI and GUI

The bridge exposes `coordinator-list`, `coordinator-setup SCENARIO`, and
`run-coordinator SCENARIO --progress-json --release`. Setup checks pinned
checkouts, coordinator/extractor builds, firmware prerequisites, and scenario
metadata. Runs stream named stage events on stderr and emit a JSON summary on
stdout with execution status, scope, failed stage, manifest, and artifact paths.

The GUI's **Coordinator roundtrip** view selects a profile and scenario, displays
its coordinator, extractor, and validators, and requires successful setup before
running the release workflow. Profile/case/dirty-mode changes invalidate setup.
It shows stage failures and available artifact links even when the CLI exits
nonzero. Regression checks remain a separate view.

Imported PSBT runs record `provenance` and `coordinator_origin: external-fixture`;
those imports remain capped at `interop-only` scope. Programmatic runs record
`coordinator_origin: generated`, coordinator completion, and verified extraction.
Full strict intent binding, hardware completion, independent extraction, required
validators, and Interop Lab must all pass for `evidence`. Structural checks,
repairs, software-only signers, and skipped/failed gates cannot acquire that scope.

## Remaining acceptance

- Restore local Docker container storage, then rerun the four planned cases with
  `--release` and require Interop Lab to pass every snapshot.
- Inspect the resulting manifests for `verification_scope: evidence` before
  treating these cases as release evidence.

See `docs/runbook.md` for commands and `docs/gui_runbook.md` for GUI operation.
