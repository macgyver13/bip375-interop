```mermaid
flowchart TD
    A["Choose a profile and Changed code"] --> B{"What do you want to check?"}
    B -->|"Full gate"| C["BIP-375 + MuSig2 baseline<br/>Changed code: harness"]
    B -->|"One codebase"| D["Choose its baseline<br/>Select the changed codebase"]
    B -->|"Development deltas"| O["Live development<br/>Compare with baseline"]
    O --> P["Review commit and file deltas<br/>Preview affected cases"]
    P --> E
    C --> E["1. Check setup"]
    D --> E
    E --> F{"Missing checkout?"}
    F -->|Yes| G["Fetch pinned sources<br/>Clones into this profile's interop.yaml paths"]
    G --> H["Build prerequisites in a shell<br/>See the Setup prerequisites link"]
    H --> E
    F -->|No| I["2. Preview cases<br/>Review selected and blocked cases"]
    I --> J["3. Verify now<br/>Watch case and MuSig2 progress"]
    J -->|"preflight failed"| H
    J --> K["Read the report<br/>Coverage → issues → reasons"]
    K --> L{"Updating accepted code revisions?"}
    L -->|Yes| M["Put accepted commits in baseline checkouts<br/>Select original baseline<br/>Preview pin changes → Update pins"]
    M --> N["Verify again and review expectations.yaml"]
```

## Coordinator PSBT roundtrip

Select **Coordinator roundtrip** and the run profile, then:

1. **List coordinator cases** loads the coordinator scenarios supplied by the Python harness. Select a case and review its coordinator, extractor, and independent validators.
2. **Check coordinator setup** checks the selected case's signer, coordinator, extractor, and validator prerequisites. Missing prerequisites appear below the controls. The run button remains disabled until setup reports ready.
3. **Run full roundtrip** creates the PSBT from the authoritative scenario, completes the signer/coordinator lifecycle, finalizes and extracts the transaction, and runs the full release gate. Stage status and failure reasons remain visible even if the command fails.
4. Review **Execution** and **Evidence scope** separately. A completed roundtrip does not promote `interop-only` or `not-evidence` to evidence. A failed release stage reports failed execution and its failed stage, even when transaction extraction already succeeded. Extracted artifacts remain available; `not-evidence` remains `not-evidence`. Open the signed PSBT, finalized PSBT, raw transaction, or run manifest when those artifacts are returned.

Changing the profile clears the coordinator catalog and setup result. Changing the case or the uncommitted-checkout option clears setup readiness and the previous roundtrip result. Run setup again before starting another selection. Regression checks retain their existing profile/project workflow.

The GUI uses `coordinator-list`, `coordinator-setup SCENARIO`, and `run-coordinator SCENARIO --progress-json --release` through the existing Python CLI bridge. A missing command or an empty catalog leaves the run disabled. Native coordinator manifests come from Python; the GUI has no scan-key or manifest text fields. Imported external fixtures continue to use the CLI `run --psbt` workflow.
