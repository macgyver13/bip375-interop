# Runbook

Operator guide for the BIP-375 Interop desktop app, CLI workflows, hardware firmware
simulators, local builds, and known gotchas. Normative CLI signatures, JSON schemas, exit
codes, and provider honesty rules live in [contract.md](contract.md); design philosophy
lives in [principles.md](principles.md).

## Desktop App

The desktop app is a local Python HTTP + Server-Sent Events (SSE) backend
(`src/sp_interop/server.py`) serving an offline dark-mode frontend (`src/sp_interop/ui/`)
inside a native macOS `WKWebView` window (`desktop/BIP375 Interop.app`).

Every button runs the exact same canonical `sp-interop` CLI commands and writes the exact
same JSON reports under `artifacts/runs/`. Only one execution job runs at a time
(concurrent launch attempts return HTTP `409 Conflict`) because simulators, QEMU, and
regtest share local resources.

### Launching and Installing

```bash
# Open the native macOS desktop window (builds desktop/BIP375 Interop.app if needed)
just ui
# or
.venv/bin/python -m sp_interop.cli ui
```

| Command | Behavior |
|---|---|
| `sp-interop ui` | Builds `desktop/BIP375 Interop.app` if missing or stale and opens the native window. |
| `sp-interop ui --browser [--port N]` | Starts the local server on `127.0.0.1` and opens the UI in your default browser. |
| `sp-interop ui --serve-only [--port N] [--print-url]` | Starts the local server only (used internally by the `.app` wrapper). |
| `sp-interop ui --build-app` | Compiles `desktop/BIP375 Interop.app` without opening a window. |
| `sp-interop ui --install-app` (or `just install-app`) | Builds and installs/updates `~/Applications/BIP375 Interop.app` for Finder and Spotlight. |

Closing the window or pressing `Cmd+Q` terminates the local Python server and any active
child process group cleanly.

**Picking up local harness edits while the app is open:**
- UI assets (`src/sp_interop/ui/`): press **`Cmd+R`** (`View -> Reload`).
- Providers, vectors, or YAML configs: no restart needed (each job spawns a fresh CLI subprocess).
- Backend server (`src/sp_interop/server.py`): quit (`Cmd+Q`) and reopen the app.
- Swift wrapper (`desktop/BIP375InteropApp.swift`): run `sp-interop ui --install-app`, then quit and reopen.

### Global Header Controls

- **Vectors / Interop / Projects**: Switches between the three question-first workflows.
- **Allow dirty checkouts**: Persisted toggle passing `--allow-dirty` to vector runs and
  interop runs when checkouts have uncommitted work.
- **Job status pill, Log, and Cancel**: Streams live progress events over SSE
  (`cell_done`, `hop_done`, `build_log`, `run_done`). Click **Log** to inspect live output,
  and **Cancel** to terminate an active run cleanly.

---

## Workflows (GUI and CLI)

### 1. Vectors

Use **Vectors** (`sp-interop vectors`) to evaluate a BIP-375 vector set across ecosystem
projects, compare two vector or provider revisions, inspect failures, and export a
Markdown assessment for a BIP PR.

- **Run Configurator**:
  - **Vector Source**: Pick the default working checkout or any discovered revision from
    `bips` or `bip375-test-generator`, or enter a custom target/path (e.g. `bips@2324@pr`).
  - **Spec Revision**: Optionally pin `bip375-reference` to a specific `bips` revision.
  - **Compare With**: Compare during the run against a saved report or another revision, or
    enter a `Compare Provider Revision` (`id@rev`).
  - **Instant Diff (No Rerun)**: Pick two saved `sp-interop.vector-matrix/1` runs and click
    **Diff Saved Runs** to compute regressions, improvements, shifts, and Markdown
    immediately without re-running providers.
  - **Projects**: Filter using presets (**All**, **Judges only**, **Signers only**) or
    individual checkboxes, then click **Run Vectors**.
- **Summary Bar & Comparison Panel**: Shows source/spec metadata, exit badge, per-project
  `P / F / D / U / E` score pills, and **Copy Markdown** / **Download .md**.
- **Interactive Vector x Project Matrix**:
  - Filter by **All**, **Failures only**, or **Disagreements only**, narrow by section
    (`valid`, `invalid`, `workflow`), or search by vector ID, description, task, or reason.
  - Click any status pill (`pass`, `fail`, `differs`, `unsupported`, `error`) to open the
    **Cell Inspector** drawer with full vector metadata, exact reason, field differences,
    judge votes, `rule_ids`, artifact path, **Inspect Input PSBT** / **Inspect Output
    Artifact** structured map views, and **Copy Vector Markdown**.

### 2. Interop

Use **Interop** (`sp-interop interop`) to verify end-to-end multi-party compatibility
across Coordinators, Signers, Finalizers, Extractors, `tx-verify`, BIP-352 receivers, and
optional BIP-376 spenders.

- **Test One Project (Gate)**:
  - Pick a project, time budget, **Offline** or **Regtest** backend, and optional **BIP-376
    spend cases only** filter.
  - Click **Preview Cases** (`--dry-run`) to inspect the pairwise matrix and any coverage
    gaps before clicking **Run Gate**.
- **Custom Chain / Pinned Case**:
  - **Saved or Pinned Case YAML**: Pick any file from `cases/*.yaml` or
    `cases/pinned/*.yaml`, review its parsed role metadata, pick Offline/Regtest, and click
    **Run Selected Case**.
  - **Assemble Custom Role Chain**: Pick Coordinator, ordered Signers, Resolver, Finalizer,
    Extractor, Receivers, optional BIP-376 Spender, input type, and contribution mode, then
    click **Run Custom Chain**.
- **Run Overview and Hop Inspector**:
  - Displays verdict badge, clean/known/stopped/new case counts, root causes, and **Ground
    Truth** summary (script verification, receiver scans, BIP-376 spend, mempool/mined).
  - Select a case to inspect its hop table, replay it (**Replay** / **Replay (Regtest)**),
    promote it to `cases/pinned/<name>.yaml` (**Promote**), or export it as a BIP-375 test
    vector (**Export Finding (BIP Vector)** with JSON preview, Copy JSON, and Download JSON).
  - Click any hop row to open the **Hop Inspector** showing invariant failures, PSBT
    semantic diffs, per-judge verdicts and `rule_ids`, and **Inspect PSBT / Tx** structured
    global/input/output map inspection.

### 3. Projects

Use **Projects** (`sp-interop projects`) to inspect project health, checkouts, truthful
tested revisions, builds, branch switches, and one-click per-project vector tests.

- **Refresh** reloads `sp-interop projects status`; **Verify All (--hello)** launches each
  installed provider to verify its live `hello` capabilities against declared roles.
- **Project Table**:
  - Shows installed state, claimed roles, VCS (`git` or `jj`), current branch/HEAD, dirty
    file count, **Tested Revision**, and **Last Test** (compact `P / F / D / U` score pill
    for projects tested in the session; click to reopen its card).
  - Shows **MISMATCH** warnings when `revision_matches_checkout` is false and **STALE**
    warnings when tracked sources changed since the last build stamp.
- **Actions**:
  - **External test**: Runs `sp-interop projects check <id> --progress-json` against the checkout's
    current branch/commit (including dirty working trees) and opens a visual **Project Test**
    summary card with `P / F / D / U` score pills (overall and per role), itemized
    **Failures** and **Differs** tables (click any row to inspect PSBT maps and judge
    votes), **Open Matrix**, **Rebuild & Re-test** when stale, and a collapsible **Details**
    JSON toggle.
  - **Internal test** (Coldcard only): Runs `sp-interop projects internal-test <id>
    --progress-json`, streams pytest output in the job log drawer, and opens an **Internal
    Test** card with the verdict, pass/fail/error/skip counts, the checkout revision and dirty
    state, and each failing test with its reason. It does not change the External test score
    and writes nothing under `artifacts/runs`.
  - **Rebuild**: Runs `sp-interop projects build <id> --progress-json` and streams compiler
    output in the job log drawer.
  - **Switch Rev**: Opens a revision modal populated from `sp-interop projects revisions`
    with options to rebuild after switching (`--build`) or force over dirty files
    (`--force`).

---

## Hardware Signers and Real-Firmware Validation

Coldcard and Jade run their real firmware, not a model of it; Krux and SeedSigner run their
upstream Python signer code directly from their configured checkouts:

- **`coldcard`**: Runs the Coldcard simulator (unix MicroPython port of the firmware) as a
  headless worker. Needs a built simulator and `<coldcard checkout>/ENV/bin/python`; the
  harness venv does not need `ckcc` or `hid`. `sp-interop projects build coldcard` runs the
  simulator build from Coldcard's README. `sp-interop projects internal-test coldcard` runs
  Coldcard's own `test_bip352_vectors.py`, `test_bip375_vectors.py` and
  `test_silentpayments.py` (excluding `onetime`, `veryslow` and `manual` markers) from
  `testing/` against a private `--segregate` simulator, with no retries. It sets `PYSECP_SO`
  to `/opt/homebrew/lib/libsecp256k1.dylib` when unset, gives pytest a private `TMPDIR` so
  parallel Coldcard test runs do not overwrite each other's parameters, reads counts and failures from
  pytest's junit XML, and on exit or cancel stops the simulator's process group and removes
  only the files named by its own pids: `/tmp/ckcc-simulator-<pid>.sock`,
  `/tmp/cc-simulators/<pid>`, and the `ckcc-client-<pid>-<pytest pid>-*.sock` names a killed
  pytest leaves behind. Exit 0 is a
  pass, 1 a test failure, 2 anything that kept the tests from running (missing build,
  simulator not ready, conftest import error, no tests collected). It does not use
  `testing/run_sim_tests.py`.
- **`jade`**: Boots `build/flash_image.bin` in `qemu-system-xtensa` (on `PATH` or under
  `~/.espressif/tools/qemu-xtensa/`) and talks to it over JadeAPI. `sp-interop projects
  build jade` requires `IDF_PATH` set to an ESP-IDF checkout.
- **`krux`**: Runs Krux's `PSBTSigner` headless against its checkout and `vendor/embit`
  submodule.
- **`seedsigner`**: Runs `SilentPaymentsPSBT.parse`, `sign_with`, `PSBTParser.trim()`, and
  `validate_sp_export()` inside an isolated worker against the configured SeedSigner
  checkout (using `<checkout>/.venv/bin/python` when present).

Device workers stay warm across requests and restart automatically when the seed changes.

### Three Ways to Validate a Firmware Build (Fastest First)

1. **Vector sign tasks on devices** (or click **Test** in the **Projects** tab):

   ```sh
   sp-interop vectors run --provider coldcard,jade --markdown
   ```

   Each `sign` / `fail_sign` vector is fed to the device unchanged. Refusing a valid vector
   is `differs`; signing an invalid vector is `fail`.

2. **End-to-end multi-party chain**:

   ```sh
   sp-interop interop run --coordinator btclib --signer coldcard --signer jade \
       --finalizer spdk --receiver spdk
   ```

   Every PSBT a device returns is checked by every judge and the strict additive merge; the
   extracted transaction is script-verified and receivers must find their outputs. Use
   `sp-interop interop gate --project coldcard` (or **Interop -> Test One Project**) for
   the pairwise set.

3. **Compare a firmware branch against the current one**:

   ```sh
   sp-interop vectors run --provider coldcard --json          # report A
   sp-interop projects switch coldcard my-branch --build
   sp-interop vectors run --provider coldcard --json          # report B
   sp-interop vectors diff A/report.json B/report.json --markdown
   ```

   (`--compare-provider ID@REV` automates this in one step for pure-Python/library
   providers, but exports the old revision without compiling firmware, so use the two-run
   diff above for devices.)

Real-firmware pytest tests are skipped by default and can be run with:

```sh
SP_INTEROP_DEVICES=1 pytest -q -m device tests
```

---

## Local Dev Builds

`sp-interop projects build <id>` builds tracked artifacts and writes a content-addressed
build stamp so `projects status` knows the exact source revision compiled into each binary:

```sh
sp-interop projects build spdk       # builds spdk-cli, spdk-coordinator, tx-verify against local spdk (and optional rust-psbt) checkout
sp-interop projects build psbt-spec  # builds release psbt-spec binary from checkout
sp-interop projects build caravan    # builds @caravan/psbt in checkout
sp-interop projects build btclib     # refreshes btclib-wallet venv
sp-interop projects build sparrow    # builds sparrow-coordinator jar
sp-interop projects build coldcard   # builds Coldcard simulator
sp-interop projects build jade       # builds Jade QEMU flash image (needs IDF_PATH)
```

For `spdk`, `sp-interop projects build spdk` passes Cargo `--config patch...` flags on the
command line pointing at your configured `spdk` (and optional `rust-psbt`) checkouts
without modifying `Cargo.toml`. Avoid committing local `spdk-cli/Cargo.lock` or
`spdk-coordinator/Cargo.lock` rewrites produced by local path patches (`git checkout --
spdk-cli/Cargo.lock spdk-coordinator/Cargo.lock` restores pinned lockfiles).

---

## Known Gotchas

- **Jade stale firmware image**: A Jade source edit does not take effect until
  `build/flash_image.bin` is rebuilt. QEMU boots whatever image is on disk without error;
  `projects status` flags it `STALE`. Rebuild via `sp-interop projects build jade` (or the
  **Rebuild** button in the Projects tab).
- **Coldcard testnet prefix on regtest**: Coldcard's simulator sets the chain to `XTN` on
  every seed load, so it formats `tb1...` addresses even on regtest. The witness program is
  identical; always compare script bytes, not address strings.
- **Process-group cleanup**: Device workers run in their own process group and are signaled
  together on stop. If a run is killed with `SIGKILL`, check for a leftover
  `qemu-system-xtensa` or `simulator.py` process.
- **Dirty checkouts**: CLI vector and interop commands refuse dirty checkouts unless
  `--allow-dirty` (or the app header toggle) is set, because dirty runs are not
  reproducible. Clicking **Test** on a row in the **Projects** tab passes `--allow-dirty`
  automatically so you can test uncommitted local work immediately.
- **Discovering PR refs from remotes**: To select GitHub PR refs (`2324@pr`) in `bips` or
  `bip375-test-generator`, ensure the remote fetches PR heads
  (`+refs/pull/*/head:refs/remotes/origin/pr/*`).
