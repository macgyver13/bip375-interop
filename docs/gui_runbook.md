# GUI guide

The desktop app has three functions, chosen in the header. Only one run goes at a time: while a run is in progress the header stays on its view, since runs share the simulators, QEMU and regtest.

| Question | Use | Checkouts |
|---|---|---|
| Did a code change break a scenario that passed at the pinned baseline? Does the full release gate pass? | Regression checks | The selected profile |
| Can one coordinator take one scenario from creation to an extracted transaction that the independent validators accept? | Coordinator roundtrip | The selected profile |
| Do the providers agree with each other and with the BIP-375 vectors, role by role? Which known rule explains each disagreement? | Provider runs | Always `interop.yaml` (Live development) |

### Gates

Regression checks and the Coordinator roundtrip each choose a gate from the profile, and each screen shows the gate a click will run.

| Function | Profile | Changed code | Gate |
|---|---|---|---|
| Regression checks | BIP-375 + MuSig2 baseline (or its fetched variant) | harness | `check --release`: every scenario with the independent validators and Interop Lab, then both MuSig2 regtest legs |
| Regression checks | any other combination | any | `check --exhaustive`: matching scenarios with the independent validators, no Interop Lab, no MuSig2 legs |
| Coordinator roundtrip | either baseline (or a fetched variant) | | `run-coordinator --release`: checks the profile's `interop.lock`, runs Interop Lab on BIP-375 snapshots, requires evidence scope |
| Coordinator roundtrip | Live development | | `run-coordinator` without `--release`: the roundtrip and independent validators, no release gate |

The two differ because the Regression release gate includes the MuSig2 regtest legs, which only the MuSig2 baseline pins, while a coordinator release only needs a pinned profile with an `interop.lock`.

## Regression checks

Choose a profile and the code that changed (**harness** means all scenarios), then:

- **1. Check setup** runs `doctor`, and on Live development also `compare --baseline-lock LOCK` against the chosen baseline.
- **Compare with baseline** (Live development) runs `compare --baseline-lock LOCK` on its own. On Live development, Preview and Verify also pass `--baseline-lock LOCK`.
- **Fetch pinned sources** runs `fetch --in-place` (original baseline profiles only).
- **2. Preview cases** runs `check --project P --dry-run` with the gate from the table above.
- **3. Verify now** runs `check --project P --progress-json` with that gate.
- **Preview pin changes** and **Update pins** run `pin --dry-run` and `pin`.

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
3. **Run full roundtrip** creates the PSBT from the authoritative scenario, completes the signer/coordinator lifecycle, finalizes and extracts the transaction, and runs the independent validators. On the baseline profiles it runs as a release, which also checks the profile's `interop.lock`. Stage status and failure reasons remain visible even if the command fails.
4. Review **Execution** and **Evidence scope** separately. A completed roundtrip does not promote `interop-only` or `not-evidence` to evidence. A failed release stage reports failed execution and its failed stage, even when transaction extraction already succeeded. Extracted artifacts remain available; `not-evidence` remains `not-evidence`. Open the signed PSBT, finalized PSBT, raw transaction, or run manifest when those artifacts are returned.

Changing the profile clears the coordinator catalog and setup result. Changing the case or the uncommitted-checkout option clears setup readiness and the previous roundtrip result. Run setup again before starting another selection. Regression checks keep their own profile and Changed code selection.

The GUI uses `coordinator-list`, `coordinator-setup SCENARIO`, and `run-coordinator SCENARIO --progress-json` (with `--release` on the baseline profiles) through the existing Python CLI bridge. A missing command or an empty catalog leaves the run disabled. Native coordinator manifests come from Python; the GUI has no scan-key or manifest text fields. Imported external fixtures continue to use the CLI `run --psbt` workflow.

## Provider runs

Select **Provider runs** for five screens. They always use the checkouts in `interop.yaml`, whatever profile the other two functions have selected: **Providers**, **New run**, **Runs**, **History** and **Rules**. The usual path is one run at a time, with no tab changes:

| Step | Screen | Result |
|---|---|---|
| 1 | New run | Start a vectors, gate, fuzz or case run. Exit 0 or 1 opens its report in Runs. |
| 2 | Runs overview | The newest run is selected. Its verdict, case bar and root causes are at the top. |
| 3 | Root cause | Expand a cause and select one of its case ids. The case detail opens at its first failing hop. |
| 4 | Case detail | The hop table, judge votes, final transaction and artifacts for that case. |
| Any time | History | Every run, filtered by kind, verdict or run id. Selecting a row opens it in Runs. |
| Any time | Rules | Each rule in `findings.yaml` with its hits over the newest runs. Selecting a hit opens that run in Runs with the rule's cause expanded. |

Every command runs from the repo root with `PYTHONPATH=src`. Python is `.venv/bin/python` when present, otherwise `python3`. Progress events stream into the status line at the top of the view. Exit codes 0 and 1 open the new run's report in Runs (exit 1 means some finding matches no rule, which is an outcome, not a failure). Any other exit, such as 2 for a setup refusal, shows the command's stderr in the error color.

**Runs** shows one run at a time. Opening Runs selects the newest report under `artifacts/v2/*/report.json`, and so does a run, replay or promote that finishes. The run selector in the overview header picks another run. It lists the ten newest runs by mode, fuzz seed, case count and start time, and **More in History…** opens History. The run's **run overview** comes first and fits one screen:

- The header shows the run selector, the run id, **All N cases** and **Open HTML report**. The selector reads like "Random fuzz · seed 1 · 16 cases · 2026-10-21 17:06", with the mode from the report's `mode_label` when it has one.
- The verdict is green **All findings explained** with "Exit 0" and the counts of findings and known root causes. When a finding matches no rule it reads "K new root causes need a look" in the warning color, with "Exit 1".
- The case bar is one bar of clean (green), known (blue), stopped (orange) and new (warning color) cases, with the counts beside it. Under it is the ground truth: scripts valid, receivers that found their outputs, and cases stopped before a transaction. Spend, mempool and mined counts appear when a run has them, and otherwise the line says "spend, mempool: not in this run".
- **Root causes** lists each cause with a status badge (new, known, upstream-reported or wontfix), a "stops cases" badge when it stops cases, its title, its detail, and its case and finding counts. Select a cause to see where its findings land (provider and role, with counts), its rule, and its case ids. Each case id is a button. Clicking it selects the case, selects its first failing hop (one with an invariant failure, a provider error or a reject vote, else the first hop), and scrolls the case detail into view.
- **Where findings land** is a grid of providers by roles. Each painted cell shows its finding count, and its hover text names the provider, role and count. A faint dot marks a role the provider did not run. The legend names the colors.

A report without an `overview` block gets the same overview computed from its cases. A case with a finding that matches no rule is new. Otherwise a case that stopped before a transaction is stopped, a case with findings is known, and the rest are clean. Findings group by rule id. Rule-less findings group by class, dissenting judge and reason.

For a vectors-mode report, a provider by role grid follows the overview, with pass / differs / fail / unsupported counts per workflow role (fail in the error color, differs in the warning color), then a judge agreement table. A run given a target first names where its vectors came from and the bips revision the reference judge ran at (target and short commit), then any warnings in the warning color (vectors that nest `task` under `supplementary`, or a generator commit that changed the generator but not its vectors file).

A run made with a baseline (**Compare with** under New run) ends with **Changes against** the baseline run id, and the judge table reads "4 → 6" where a count moved. **Open the baseline run** selects it. Changes are grouped by judge, or by provider and role for workflow steps, and list each vector whose status moved onto the wrong side (disagree, error, fail or differs) or between two settled statuses, with the reason in the warning color. A judge whose votes errored gets one line with the count and the last line of the error. A new vector that every judge handles correctly is not listed as a change. Then come **Added vectors**, **Removed vectors**, **Still on the wrong side, unchanged** (open by default) and, collapsed, the vectors with a new PSBT and no status change. Each vector in this run is a link that selects its case. Vectors are paired by description, not case id, so an inserted vector does not shift the comparison.

A vectors run without a baseline offers **Compare with** below the judge table, listing the other vectors runs. Picking one runs `vectors-diff BEFORE AFTER --json` on the two reports already on disk (no rerun) and shows the same Changes panel, with a spinner while it runs and the command's error in the error color if it refuses (for example a report that is not a vectors report).

Below the overview, the selected case opens its detail:

- The header shows the case id, its status and **Open HTML report**, which opens the run's `report.html`. The meta line shows the seed, the case's backend (the run's backend for reports that do not record one), run id and checkout state.
- **Replay** runs `replay REPORT CASE` on the backend the case recorded, and **Replay on regtest** adds `--chain regtest`. Both are disabled while another job runs. The replay command has no progress flag, so the status line shows a spinner. When it ends, its report opens in Runs, and the status line says whether the original outcome was reproduced.
- **Pinned name** holds the name for **Promote**, which runs `promote REPORT CASE --name NAME` and writes `cases/pinned/NAME.yaml`. The name starts as the case id, and a blank name leaves the CLI default. The status line shows the written path, or the refusal (for example, a name that already exists).
- The hop table has one row per hop: number, role, provider, status, note, invariants, then one column per judge. The note is the hop's free-text note, such as `resolved-early` or `pruned finalized inputs 0`. Hops with phase `spend` sit under a **Spend** heading after the lifecycle hops. Reject and error cells use egui's warning and error colors. Select a hop to read each judge's verdict and reason.
- The final transaction panel shows the script check, each receiver's found count, the BIP-376 spend verdict and reason from `final.spend`, and the mempool and mining checks. A check that did not run reads "not run, offline" or "not run".
- **Shrunk case** appears when the fuzzer shrank the case. It shows the shrunk spec as indented `key: value` lines, the attempt count, and **Promote shrunk**. The CLI promotes the shrunk spec whenever a case has one, so both Promote buttons write the shrunk spec.
- The artifacts panel lists the files in the case's artifact directory.

**Providers** runs `python -m sp_interop.cli providers --json` and lists each provider with its kind, kit membership, installed state (or the reason it is not installed) and one column per role: a dot marks a claimed role, a faint dot an unclaimed one; hover a mark to name it. The table scrolls sideways in a narrow window. The ladder above the table shows Level 0 (Conformance, ready when `bip375-reference` is installed), Level 1 (Kit, ready when every kit provider is installed), Level 2 (Partners, a count of installed non-kit providers) and Level 3 (Published, ready when a published report path is set). The published path is saved with the app's settings. Refresh rereads the registry.

Clicking any line of a provider's **Source** cell opens its delta panel below the table. The panel runs `providers --delta ID --baseline-lock LOCK --json` in the background, and it is read-only. Its header shows the provider id and the checkout path, with **Compare with** choosing the lock to compare against: `baseline/interop.lock` (BIP-375 baseline) or `baseline-musig2/interop.lock` (BIP-375 + MuSig2 baseline). Three sections follow:

- **Uncommitted files** (open by default) lists the staged, unstaged and untracked files, each with its added and removed lines. A binary file reads "binary", and an untracked file counts all its lines as added.
- **Changed since the build** (open when the build is stale) lists the tracked files that were added, removed or changed since the build stamp was written. A provider with no stamp says so, and so does one this harness does not build.
- **Against baseline** gives the locked and live commits, the ahead and behind counts, the commit history and the changed files, as the Regression checks view does.

For spdk, a note says the tested code is pinned in `spdk-cli/Cargo.toml`, with the pinned spdk and rust-psbt revisions, so the checkout's ahead and behind may not be what ran. A local development build gets no note. A section that cannot be read shows its reason in place of its rows. Right-click Copy works on paths and commit lines, **Copy all** copies the whole panel, and **Open in Regression checks** switches to the Regression checks view on the Live development profile. Clicks wait while another job runs.

**New run** starts with **Allow dirty checkouts**. Tick it when any checkout has uncommitted work (a built Coldcard always does); it passes `--allow-dirty`, and the run is marked non-reproducible. Without it such a run stops with exit 2, "checkout is dirty". Then pick one of four modes:

- **Vectors** runs `sp_interop.cli vectors` against every installed provider. **Vectors** takes a `checkout@rev` target in bips or bip375-test-generator (for example `bips@2316@pr`); blank runs the bips checkout as it is. **Spec** is the bips revision the reference judge runs at; blank uses the same bips commit for bips vectors and `bips@master@origin` for generator vectors. **Compare with** picks an earlier vectors run as the baseline (`--baseline`). **Judges only** skips the workflow role tier and its devices (`--judges-only`). The vectors command has no progress flag, so the view shows a spinner until the report opens in Runs. A target that cannot be used (unknown, conflicted, or divergent) stops with exit 2 and its reason.
- **Gate** runs `sp_interop.cli gate --project ID --progress-json`, where ID is the provider under test from the dropdown. Budget is optional: a blank field leaves the CLI default (10m). **Preview cases** runs the same command with `--dry-run` and lists the generated case ids without running them.
- **Fuzz** runs `sp_interop.cli fuzz --seed N --budget T --progress-json`. The seed is required, and **Random** fills it with a number under one million. Budget is required (for example `90s`, `10m` or `1h`). Max cases is optional. The regtest sample slider (0 to 1) sends `--regtest-sample F` for offline runs. Regtest sends `--chain regtest` instead, which runs every case on regtest, so the slider is disabled. The report opens in Runs when the run ends.
- **Case** runs `sp_interop.cli case run PATH --progress-json`. Pick a case from the dropdown: it lists `cases/*.yaml`, then the converted scenarios in `cases/pinned/`, by id. Hovering an entry shows who creates, signs, finalizes and spends; entries needing a provider that is not installed are dimmed, and selecting one shows which (open Providers once so the installed list is known). The field below takes any other case path relative to the repo root. New case files appear after Runs > Refresh or a restart.

Offline and Regtest pick the prevout backend for Gate, Fuzz and Case. Regtest adds `--chain regtest`.

Below the case detail, the **Cases** list is collapsed under **All N cases**. Each entry shows the case id, its status, finding count and label. Selecting one selects that case and scrolls the detail into view. **Coverage gaps** is also collapsed: each uninstalled provider, why, and what installing it would add (a pairwise case count for gate and fuzz runs, the roles it would test for vector runs).

**History** lists every report under `artifacts/v2/*/report.json`, newest first, one row per run: started time, kind, case count, verdict and run id. The kind is the report's mode label. The verdict reads "explained", or the number of new root causes in the warning color. Filters at the top narrow the rows by kind (All, Single case, Project gate, BIP-375 vectors, Random fuzz or Replay), by verdict (All, New problems or Explained), and by the run id, matched without regard to case. Selecting a row opens that run in Runs. Reports that cannot be read are listed with their errors under a collapsed **Unreadable reports** section.

**Rules** lists the rules in `findings.yaml` at the repo root, one entry per rule: its title (or its id), status badge, what it matches (provider, role and class, where `*` or an empty field means any), its detail and its reference. Hit counts cover the newest 20 readable runs: how many of them matched the rule, and how many findings it matched. A rule that no run in that window matched reads "Not hit in last 20 runs". That can mean a fix has landed. Selecting a rule lists the recent runs it hit. Selecting one of those runs opens it in Runs with the rule's cause expanded in the overview.
