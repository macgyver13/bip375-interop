# Wallet Coordinator Plan for BIP-375 Interop

This plan details adding the **Coordinator** role to `bip375-interop`, sequenced in order: **SPDK**, **btclib-wallet**, **Caravan**, and **Sparrow**.

---

## 1. Role Boundary & Lifecycle

Coordinators sit at the transaction boundaries, not in the multi-party round dance:

```
[Coordinator: create_psbt]
           │
           ▼
[Harness: bind_intent] (roadmap2 Workstream B: verify prevouts, amounts, recipient SP info)
           │
           ▼
[Signer Workers: contribute ──> sign rounds] (Coldcard, Jade, SeedSigner)
           │
           ▼
[Harness Precondition: assert external hardware shares present]
           │
           ▼
[Coordinator: resolve_output_scripts] (derives scriptPubKeys from shares, clears modifiable flags)
           │
           ▼
[Finalizer / Extractor: coordinator or delegated validator] (assemble witnesses, extract tx)
           │
           ▼
[Independent Release Validators: SPDK / btclib / Caravan / Interop Lab]
```

### Invariants & Rules

1. **Intent Binding Is Authoritative (`roadmap2.md`)**: The harness never trusts coordinator-emitted bytes. Before handing an initial PSBT to signers, `verification.py:bind_intent` validates input prevouts, script types, amounts, and `PSBT_OUT_SP_V0_INFO` against `scenario.yaml`.
2. **External Share Precondition for Resolution**: In `spdk-wallet`, `commit_sp_outputs` will automatically synthesize a local global share if external shares are missing. The harness/adapter must explicitly verify that hardware shares (`PSBT_IN_SP_ECDH_SHARE` / `PSBT_GLOBAL_SP_ECDH_SHARE`) are present before calling resolution; otherwise, the test silently degenerates into SPDK-native signing.
3. **Independent Evidence & Extractor Requirement**:
   - A coordinator run cannot cite itself as an independent validator (e.g., a Caravan-coordinated run cannot use Caravan as release evidence; an SPDK-coordinated run cannot use `spdk-cli` as release evidence).
   - Every milestone's independent validator gate must include a real finalizer/extractor (`spdk-cli` or `btclib`), not Caravan alone (which only validates structure/resolution and leaves input finalization unimplemented).
4. **Delegated Finalization**: Finalization/extraction is optional on the coordinator interface. Caravan implements BIP-375 creation and output script resolution but leaves input finalization (`isReadyForInputFinalizer`) unimplemented. Where a coordinator only resolves outputs, finalization delegates to SPDK or btclib.
5. **Manifest Labels**:
   - `evidence`: Programmatic coordinator creation + intent binding + hardware signer completion + resolution + independent finalizer/extractor and release validators passed.
   - `interop-only`: Static fixture imports without programmatic creation, or flows skipping independent finalizer verification.

---

## 2. Shared Coordinator Adapter Interface

Located in `src/bip375_interop/adapters/base.py`:

```python
class CoordinatorAdapter(Protocol):
    backend: str
    version: str

    def plan_create(self, scenario: Scenario) -> CommandPlan:
        """Command to emit unsigned BIP-375 PSBTv2 from scenario inputs and recipients."""
        ...

    def plan_resolve(self, psbt_path: Path) -> CommandPlan:
        """Command to ingest signed PSBT, compute SP output scripts, and clear modifiable flags."""
        ...

    def plan_finalize_and_extract(self, psbt_path: Path) -> CommandPlan | None:
        """Optional command to finalize input witnesses and extract raw transaction."""
        ...
```

---

## 3. Implementation Order

### Stage 1: SPDK (`spdk-wallet`)

* **Role**: Primary native Rust library coordinator.
* **Architecture**: Dedicated helper crate `spdk-coordinator/` at the repository root. Keeps `spdk-cli` strictly as the independent validator.
* **Public APIs (`spdk_wallet::client::spend`)**:
  - **Setup**: Instantiate `SpClient` with deterministic test wallet state and declared scenario UTXOs as `Vec<(OutPoint, DiscoveredOutput)>`.
  - **Create**:
    - `propose_drain_selection` or `propose_coin_selections` for coin selection.
    - `SpClient::create_transaction_from_selection` (or `create_drain_transaction_from_selection`) builds the unsigned BIP-375 PSBTv2 with `SpV0Info` (`0x09`) and `tx_modifiable` (`0x06`).
    - *Boundary*: Export the PSBT before calling `commit_sp_outputs` so SPDK does not synthesize local spend shares.
  - **Precondition & Resolve**:
    - *Precondition*: Assert `PSBT_IN_SP_ECDH_SHARE` or `PSBT_GLOBAL_SP_ECDH_SHARE` was added by signers.
    - `SpClient::commit_sp_outputs(psbt)`: derives SP output scripts from hardware shares and clears modifiable flags.
    - `SpClient::finalize_inputs(psbt)` $\to$ `SpClient::extract_transaction(psbt)`.
* **Release Validator Requirement**: Independent finalizer/extractor `btclib_validate.py`, plus `caravan` and `interop_lab` (respecting upstream SPDK's unreviewed crypto notice; `spdk-cli` cannot validate its own coordinated run).

---

### Stage 2: btclib-wallet (`btclib_wallet`)

* **Role**: Python reference library coordinator.
* **Architecture**: Standalone script `btclib_coordinator.py` invoked in `baseline/btclib-wallet/.venv`.
* **Public APIs**:
  - **Create**:
    - `btclib_wallet.tx_builder.build_psbt(...)`: composes declared `PsbtIn` entries, outputs, fee estimation, and change.
    - *Format Conversion*: `build_psbt` returns PSBTv0; runner must call `psbt.to_v2()` before serializing.
    - Sets `PsbtOut.sp_v0_info` and global `tx_modifiable`.
  - **Resolve**:
    - `btclib_wallet.psbt.silent_payments.set_output_scripts(psbt)`: derives recipient output scripts from hardware shares and clears modifiable flags.
  - **Finalize**:
    - `btclib_wallet.psbt.psbt.finalize(psbt)` $\to$ `extract_tx(psbt)`.
* **Release Validator Requirement**: Independent finalizer/extractor `spdk-cli`, plus `caravan`.

---

### Stage 3: Caravan (`@caravan/psbt`)

* **Role**: TypeScript / Node.js library coordinator.
* **Architecture**: Script `caravan_coordinator.cjs` running in `baseline/caravan`.
* **Public APIs (`packages/caravan-psbt/src/psbtv2/psbtv2.ts`)**:
  - **Create**:
    - `const psbt = new PsbtV2()`
    - `psbt.addInput({ previousTxId, outputIndex, sequence, witnessUtxo, ... })`
    - `psbt.addOutput({ amount, script, silentPayment: { bscan, bspend } })` or `psbt.addSPV0Info(...)`
    - Sets `PSBT_GLOBAL_TX_MODIFIABLE`.
  - **Resolve**:
    - `psbt.hasCompleteECDHCoverage()`: confirms all hardware shares are present.
    - `psbt.computeSilentPaymentOutputScripts()`: derives and sets the scriptPubKeys.
  - **Finalization**:
    - Delegated to `spdk-cli` or `btclib_validate.py` because Caravan's `isReadyForInputFinalizer` is unimplemented.
* **Release Validator Requirement**: Independent finalizer/extractor `spdk-cli` and `btclib_validate.py` (Caravan cannot validate its own coordinated run).

---

### Stage 4: Sparrow

* **Role**: Desktop wallet wire-format coordinator.
* **Strategy**:
  1. **Phase 1 (Exported Fixture)**:
     - Produce a static PSBT from the Sparrow GUI using a known test seed from `test_seeds.py`.
     - Record exact provenance in scenario YAML: Sparrow version/commit, input prevouts, amounts, recipient `sp1...`, and raw `PSBT_OUT_SP_V0_INFO` hex.
     - Harness runs `bind_intent` $\to$ Coldcard/Jade workers sign $\to$ SPDK and btclib validators verify.
     - Manifest label: `interop-only: external-coordinator-fixture`.
  2. **Phase 2 (Headless Runner)**:
     - Build a minimal Java runner (`sparrow-coordinator/`) compiled against `com.sparrowwallet.drongo` classes once a specific Sparrow/Drongo checkout is pinned and its public APIs are verified.
     - Invokes Drongo to build the PSBT from declared inputs and re-import for output script resolution.

---

## 4. Scenario Matrix & Deliverables

| Milestone | Deliverable | Target Scenario | Evidence Scope | Release Validators |
|---|---|---|---|---|
| **M1: SPDK** | `spdk-coordinator` crate (`create`, `resolve`, `finalize`) | `bip375-spdk-coord-coldcard-single.yaml` | `evidence` | `btclib`, `caravan`, `interop_lab` |
| **M2: btclib** | `btclib_coordinator.py` (`build_psbt` + `to_v2` + `set_output_scripts`) | `bip375-btclib-coord-jade-single.yaml` | `evidence` | `spdk`, `caravan` |
| **M3: Caravan** | `caravan_coordinator.cjs` (`PsbtV2` builder + `computeSilentPaymentOutputScripts`) | `bip375-caravan-coord-coldcard-jade.yaml` | `evidence` (delegated finalizer) | `spdk`, `btclib` |
| **M4: Sparrow** | Phase 1 fixture provenance + Phase 2 Drongo runner | `bip375-sparrow-coord-coldcard-single.yaml` | `interop-only` (M4.1) / `evidence` (M4.2) | `spdk`, `btclib` |
