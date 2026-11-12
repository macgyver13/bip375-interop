# Vector impact evaluation plan

Status: Phases 1 to 4 done except the items marked open. Target tool is `sp-interop consumer-test`.

## Objective

Build an automated mechanism in `bip375-interop-v2` to evaluate and sequence changes across:
1. BIP-375 test vectors (from `bip375-test-generator` revisions or PRs).
2. The BIP-375 reference specification and validator / test runner (in `bips/bip-0375`).
3. Consumer projects, libraries, and hardware wallets (such as `rust-psbt`, `spdk`, `btclib-wallet`, `seedsigner`, `coldcard`, `jade`, `caravan`).

The system enables stepping through upcoming test vector additions, testing them against the PSBT spec and downloaded codebases, and producing impact reports that show which wallets or libraries are affected, what flips from pass to fail (or vice-versa), and what the recommended PR resolution and dependency sequencing should be.

## System architecture

### 1. Unified revision resolution and tree export (`checkout@rev`)
Instead of switching working directories in live repositories, the harness reads revisions directly from version control:
- Supports Jujutsu (`jj`) revisions and Git SHAs / branches.
- Resolves revision symbols (change IDs, bookmarks, commit IDs, relative revsets like `rev-`) to exact immutable commit IDs.
- Detects divergent change IDs in `jj` repositories (e.g. `xlttsquy` in `bips`) and fails fast with actionable hints.
- Refuses conflicted jj commits (their trees hold conflict markers) and warns when a bare bookmark name differs from its `@origin` (a stale local bookmark). Use `master@origin`, not `master`, for the upstream baseline.
- Exports a clean source tree snapshot to an ephemeral workspace under `artifacts/ephemeral/<project>-<commit-id>/` without creating extra `jj` or Git workspaces.

### 2. Dual-mode test runner (`sp-interop consumer-test`)
Runs a matrix or pair comparison across two dimensions:
- **Runner comparison:** hold test vectors constant; test project/runner before and after a change (`project@revA` vs `project@revB` against `vectors@rev`).
- **Vector comparison:** hold runner constant; test against vectors before and after a change (`project@rev` against `vectors@revA` vs `vectors@revB`).
- **Grid evaluation:** evaluate multiple runner revisions against multiple vector revisions, producing an impact matrix.
- Pairs test cases by canonical description and reports exact flip deltas (pass -> fail, fail -> pass, error messages).
- The top-level per-vector `task` is canonical: it says what a consumer must do with the vector, while `supplementary` only holds fixture data. Exported files are canonicalized (a nested `supplementary.task` is hoisted) and a warning names files that still nest it. `--nested-task` also copies the task back into `supplementary` for runners that still read it there (the bips runner from `tmzvtmwv` until it is updated). TODO: move the field in the bips stack (`tmzvtmwv` runner and committed vectors), spdk's `psbt/tests/bip375_vectors.rs`, and the generator README's `jq` example.
- A generator commit that changes `test_generator.py`, `generator_utils.py`, `psbt_backend.py` or `test_configs/` without `bip375_test_vectors.json` gets a stale-vectors warning.

### 3. Judges as the spec oracle
No new probe crate. The installed judges already cover independent implementations: `spdk` (rust-psbt), `btclib`, `caravan`, `embit` and `bip375-reference`, plus the bips runner via `consumer-test`. A vector is scored against its section (valid should be accepted, invalid rejected), so a judge that accepts an invalid vector is the impacted project. The `checks` field is not used to skip a vector, because a judge cannot be told which checks to run.

### 4. Vector runs on a target, and impact as a report diff
`sp-interop vectors --vectors <path or checkout@rev> [--spec bips@<rev>] [--baseline REPORT]` writes an ordinary vectors report (so the GUI's Runs and History show it) with three extra fields in its `vectors` block: `source` (target and commit), `spec` (the bips revision the reference judge ran at) and `warnings`. The spec defaults to the same bips commit for bips vectors and to `bips@master@origin` for generator vectors. With `--baseline`, `vectors.changes` lists every judge or workflow `provider:role` whose status on a vector changed, paired by vector description (case ids are positional and shift when a vector is inserted).

`sp-interop vector-impact <before> <after> [--spec] [--judges] [--judges-only] [--runner REV] [--nested-task] [--json]` runs both targets, the second against the first as baseline, writes both reports, and prints the per-judge counts, per-role counts and notable changes. A judge's vote on an invalid vector that carries `checks` is now comparable (any complete validator must reject an invalid PSBT); a valid vector with `checks` stays not comparable.

## Execution phases

### Phase 1: Core plumbing and reference runner evaluation
- [x] Implement revision resolution (`checkout@rev`) supporting `jj` and `git`, with divergence and conflict detection and a stale-bookmark warning.
- [x] Implement ephemeral tree snapshotting.
- [x] Implement the `consumer-test` CLI command and result pairing by vector description.
- [x] Integrate the `bips` reference test runner (`bip-0375/test_runner.py`) as the first evaluatable consumer project.
- [x] Evaluate `bips` runner change `uukqmpnx` (TX_MODIFIABLE check relaxation) against its parent `txzqrlmx` (`master@origin`). Result: no change on any generator vector set.
- [ ] Re-run the `tmzvtmwv`..`lvmvsnym` runner stack once its jj conflicts are resolved. Until then it was evaluated at the pre-rebase commits (`b58a955d`, `5fec2532`, `d993c36d`, `270397d2`, `b34128c7`) on the old #2207 base.

Findings so far (task layout normalized; vectors `lptwtpov` has 60 cases, `vrnysskq` has 44):

| Runner | `vrnysskq` | `lptwtpov` |
|---|---|---|
| `txzqrlmx` (`master@origin`) | 43 | 48 |
| `c390aafd` SIGHASH_DEFAULT for taproot | 44 | 49 |
| `760fee8a` bind derivation pubkey to prevout | 44 | 55 |
| `78344062` bind NUMS claim | 43 | 56 |
| `5fec2532` verify every per-input DLEQ | 43 | 57 |
| `d993c36d` global ECDH share vs every eligible input | 43 | 58 |
| `270397d2` require SIGHASH_ALL | 43 | 60 |
| `b34128c7` allow SIGHASH_DEFAULT in Signer rules | 43 | 60 |

- `lptwtpov` is the vector set the runner stack was built for.
- The NUMS binding change (`78344062`) fails one `vrnysskq` vector that `lptwtpov` has already fixed.
- The bips-committed vectors at `txzqrlmx` drop from 44/44 to 29/44 at `760fee8a` (no `PSBT_IN_BIP32_DERIVATION`), so the vector update must land with or before that change.

### Phase 2: Matrix visualization and impact reporting
- [x] Grid summary matrix (runner revs vs vector revs) and per-flip structured errors, from `consumer-test`.
- [ ] Evaluate the divergent `xlttsquy` (`xlttsquy/0`, `xlttsquy/1` resolve, jj hints the offsets). Both copies are conflicted; resolve them in jj first.

### Phase 3: Judge gap handling
- [x] `judge_case` in `src/sp_interop/vectors.py` no longer raises `KeyError` on vectors without `task` (current master vectors).
- [x] `providers/bip375_reference.py` falls back to master's four checks when `validate_bip375_psbt` is absent, and `--spec` pins it to a bips revision.
- Known gap: vectors without `task` are judged at stage `sign`, so a set with `task=finalize` shows judges that skip the `finalize` stage as "agree -> n/a" (seen on embit).

### Phase 4: Full ecosystem vector-impact command
- [x] `sp-interop vector-impact` as a wrapper over two `vectors` runs, diffing the reports.
- [x] `sp-interop vectors --vectors <target> --spec <rev> --baseline <report>`.
- [x] GUI: target, spec, baseline and judges-only controls in New run > Vectors; source, spec and warnings in Runs; a Changes panel for a report with `vectors.changes`; **Compare with** for two runs on disk through `sp-interop vectors-diff`.
- [x] Reports record PSBT digests per vector, the spec revision in place of the temporary checkout state, and a `mode_label` naming the target. `vectors.changes` also lists added, removed and persisting vectors and those with a new PSBT only.
- [ ] Generator PR heads: add a `refs/pull/*/head` fetch refspec to the generator remote.
- [ ] Hardware device simulator workers (coldcard, jade) as judges: they are only included when installed, and have not been run through this command.

### Phase 5: rust-psbt and downstream library integrations
- [ ] Support `rust-psbt` as a consumer project under test across PR revisions.
- [ ] Connect `spdk` builds to custom `rust-psbt` commits (`cargo-dev-patch.toml`).

### Phase 6: Codex skill creation
- [ ] Package vector impact evaluation workflows into a skill for ongoing triage and sequencing.
