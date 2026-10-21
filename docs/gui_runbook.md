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

## v2 runs

Select **v2 runs** for four screens: **Providers**, **New run**, **Runs** and **Findings**. Every command runs from the repo root with `PYTHONPATH=src`. Python is `.venv/bin/python` when present, otherwise `python3`. Progress events stream into the status line at the top of the view. Exit codes 0 and 1 open the new run's report in Runs (exit 1 means some finding matches no rule). Any nonzero exit shows the command's stderr.

**Runs** lists the reports under `artifacts/v2/*/report.json`, newest first. For a vectors-mode report, a provider by role grid comes first, with pass / differs / fail / unsupported counts per workflow role (fail in the error color, differs in the warning color), then a judge agreement table. The case list follows. Selecting a run lists its cases with their status and finding count. Selecting a case opens its detail:

- The header shows the case id, its status and **Open HTML report**, which opens the run's `report.html`. The meta line shows the seed, prevout backend, run id and checkout state.
- The hop table has one row per hop: number, role, provider, status, invariants, then one column per judge. Reject and error cells use egui's warning and error colors. Select a hop to read each judge's verdict and reason.
- The final transaction panel shows the script check, each receiver's found count, and the BIP-376 spend, mempool and mining checks. A check that did not run reads "not run, offline" or "not run".
- The artifacts panel lists the files in the case's artifact directory.

**Providers** runs `python -m sp_interop.cli providers --json` and lists each provider with its kind, kit membership, installed state (or the reason it is not installed) and role chips. Claimed roles are framed and bold. The ladder above the table shows Level 0 (Conformance, ready when `bip375-reference` is installed), Level 1 (Kit, ready when every kit provider is installed), Level 2 (Partners, a count of installed non-kit providers) and Level 3 (Published, ready when a published report path is set). The published path is saved with the app's settings. Refresh rereads the registry.

**New run** has three modes:

- **Vectors** runs `sp_interop.cli vectors` against every installed provider. The vectors command has no progress flag, so the view shows a spinner until the report opens in Runs.
- **Gate** runs `sp_interop.cli gate --project ID --progress-json`, where ID is the provider under test from the dropdown. Budget is optional: a blank field leaves the CLI default (10m). **Preview cases** runs the same command with `--dry-run` and lists the generated case ids without running them.
- **Case** runs `sp_interop.cli case run PATH --progress-json`, with a case YAML path relative to the repo root.

Offline and Regtest pick the prevout backend for Gate and Case. Regtest adds `--chain regtest`.

**Findings** lists the selected run's findings in two groups: unmatched findings, then findings that match a rule. Selecting a finding opens its case in Runs. Matched findings show the rule id. The report does not carry the rule's status, which is in `findings.yaml`. Coverage gaps from the report follow, with the provider, the reason and the roles it would add.

The Replay buttons are present but disabled until milestone M4.
