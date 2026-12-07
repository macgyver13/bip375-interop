# Desktop UI Guide

The BIP-375 Interop desktop app is a local Python HTTP + Server-Sent Events (SSE)
backend (`src/sp_interop/server.py`) serving an offline dark-mode web frontend
(`src/sp_interop/ui/`) inside a native macOS `WKWebView` window (`desktop/BIP375 Interop.app`).

Every button in the UI runs the exact same canonical `sp-interop` CLI commands and
produces the exact same JSON reports under `artifacts/runs/` that agents and terminal users
consume. Only one execution job runs at a time (concurrent launch attempts return HTTP
`409 Conflict`) because simulators, QEMU, and regtest share local resources.

## Launching the Desktop App

```bash
# Open the clickable native macOS desktop window (builds desktop/BIP375 Interop.app if needed)
just ui
# or
.venv/bin/python -m sp_interop.cli ui
```

Other launch and packaging modes:

| Command | Behavior |
|---|---|
| `sp-interop ui` | Builds `desktop/BIP375 Interop.app` if missing or stale and opens the native macOS window. |
| `sp-interop ui --browser [--port N]` | Starts the local server on `127.0.0.1` and opens the UI in your default web browser. |
| `sp-interop ui --serve-only [--port N] [--print-url]` | Starts the local server only (used internally by the native `.app` wrapper). |
| `sp-interop ui --build-app` | Compiles `desktop/BIP375 Interop.app` without opening a window. |
| `sp-interop ui --install-app` (or `just install-app`) | Builds and installs/updates `~/Applications/BIP375 Interop.app` so it appears in Applications and Spotlight. |

You can also double-click `desktop/BIP375 Interop.app` (or `~/Applications/BIP375 Interop.app`)
directly from Finder or Spotlight. Closing the window or pressing `Cmd+Q` terminates the
local Python server and any active child process group cleanly.

## Global Header Controls

- **Vectors / Interop / Projects**: Switches between the three question-first views.
- **Allow dirty checkouts**: Persisted toggle passing `--allow-dirty` to vector runs,
  interop gates/runs/replays, and project builds/checks when checkouts have uncommitted work.
- **Job status pill, Log, and Cancel**: Shows live progress events streamed over SSE
  (`cell_done`, `hop_done`, `build_log`, `run_done`). Click **Log** to inspect live output
  or stderr, and **Cancel** to terminate an active run cleanly.

## 1. Vectors

Use **Vectors** to evaluate a BIP-375 vector set across ecosystem projects, compare two
vector or provider revisions, inspect failures, and copy a Markdown assessment for a BIP PR.

- **Run Configurator**:
  - **Vector Source**: Pick the default working checkout or any discovered revision from
    `bips` or `bip375-test-generator`, or enter a custom target/path override (for example
    `bips@2324@pr` or a local JSON path).
  - **Spec Revision**: Optionally pin the `bip375-reference` validator to a specific `bips`
    revision.
  - **Compare With**: Compare during the run against a saved vector run or another
    revision, or enter an optional `Compare Provider Revision` (`id@rev`).
  - **Instant Diff (No Rerun)**: Pick two saved `sp-interop.vector-matrix/1` runs and click
    **Diff Saved Runs** to compute regressions, improvements, shifts, and Markdown
    immediately without re-executing providers.
  - **Projects**: Filter using presets (**All**, **Judges only**, **Signers only**) or
    individual project checkboxes, then click **Run Vectors**.
- **Summary Bar**: Displays source/spec metadata, exit badge, per-project Pass / Fail /
  Differs / Unsupported / Error counts, and **Copy Markdown** / **Download .md** buttons.
- **Comparison Panel**: Shown when the selected report includes a `comparison` block or
  after an instant diff. Click any change row to inspect the corresponding vector and cell.
- **Interactive Vector x Project Matrix**:
  - Filter by **All**, **Failures only**, or **Disagreements only**, narrow by section
    (`valid`, `invalid`, `workflow`), or search by vector ID, description, task, or reason.
  - Click any status pill (`pass`, `fail`, `differs`, `unsupported`, `error`) to open the
    **Cell Inspector** drawer with full vector metadata, exact error reason, field
    differences, judge votes, `rule_ids`, artifact path, and **Copy Vector Markdown**.

## 2. Interop

Use **Interop** to verify end-to-end multi-party compatibility across Coordinators, Signers,
Finalizers, Extractors, `tx-verify`, BIP-352 receivers, and optional BIP-376 spenders.

- **Test One Project (Gate)**:
  - Pick a project, time budget, **Offline** or **Regtest** backend, and optional **BIP-376
    spend cases only** filter.
  - Click **Preview Cases** (`--dry-run`) to inspect the generated pairwise matrix and any
    coverage gaps before clicking **Run Gate**.
- **Custom Chain / Pinned Case**:
  - **Saved or Pinned Case YAML**: Choose any file from `cases/*.yaml` or
    `cases/pinned/*.yaml`, review its parsed role metadata, pick Offline/Regtest, and click
    **Run Selected Case**.
  - **Assemble Custom Role Chain**: Choose Coordinator, ordered Signers, Resolver,
    Finalizer, Extractor, Receivers, optional BIP-376 Spender, input type, and contribution
    mode, then click **Run Custom Chain**.
- **Run Overview and Hop Inspector**:
  - Displays verdict badge, clean/known/stopped/new case counts, root causes, and **Ground
    Truth** summary (script verification, receiver scans, BIP-376 spend, mempool/mined).
  - Select any case from the left list to inspect its hop table, replay it on the recorded
    backend or regtest (**Replay** / **Replay (Regtest)**), or promote it to
    `cases/pinned/<name>.yaml` (**Promote**).
  - Click any hop row to open the **Hop Inspector** showing invariant failures, PSBT
    semantic diffs (added, removed, modified fields), and per-judge verdicts and reasons.

## 3. Projects

Use **Projects** to inspect project health, checkouts, truthful tested revisions, and
manage local builds and branch switches.

- **Refresh** reloads `sp-interop projects status`; **Verify All (--hello)** launches each
  installed provider to verify its live `hello` capabilities against declared roles.
- **Project Table**:
  - Shows installed state, claimed roles, VCS (`git` or `jj`), current branch/HEAD, dirty
    file count, and **Tested Revision**.
  - Displays prominent **MISMATCH** warnings when `revision_matches_checkout` is false and
    **STALE** warnings when tracked sources changed since the last build stamp.
- **Actions**:
  - **Rebuild**: Runs `sp-interop projects build <id> --progress-json` and streams live
    compiler output in the job log drawer.
  - **Switch Rev**: Opens a revision modal populated from `sp-interop projects revisions`
    with options to rebuild after switching (`--build`) or force over dirty files
    (`--force`).
  - **Check**: Runs Level 0 verification (`sp-interop projects check <id>`) and displays
    the structured JSON result.
