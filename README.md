# bip375-interop

Interoperability and compliance testing for BIP-375 (sending Silent Payments with PSBTs)
and BIP-376 (spending them). It answers two questions across the projects that implement
them:

- Which projects pass a BIP-375 vector set, and what does a vector change break?
- Do real implementations interoperate end to end when chained together as coordinator,
  signers, finalizer, extractor and receivers?

Each project is a provider: a thin shim over the project's own code that declares the
roles it plays (create, contribute, resolve, sign, finalize, extract, judge, receive).
Hardware signers run as real firmware: Coldcard in its simulator, Jade in QEMU. Every
PSBT a provider returns is checked by every judge, and an end-to-end run ends with
consensus script verification of the extracted transaction and independent receiver
scans. Disagreements become findings.

The command is `sp-interop`; the desktop app runs the same commands.

## Setup

Every project is an external checkout. The harness never vendors them; it reads their
paths from `interop.yaml` (gitignored, local paths).

```sh
python3.11 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
pip install -e <embit checkout>
cp config/interop.example.yaml interop.yaml
$EDITOR interop.yaml                 # point each checkout path at your clones
sp-interop projects status           # installed providers, revisions, stale builds
pytest -q
```

`sp-interop --config PROFILE init --kit` fetches and builds the kit (bip375-reference,
btclib, spdk, tx-verify) at the commits pinned in that profile's `interop.lock`.

Per-project prerequisites (`sp-interop projects build ID` builds most of them):

| Checkout | Needs |
|---|---|
| jade | `qemu-system-xtensa` on `PATH` (or under `~/.espressif`), and a built `build/flash_image.bin` (`projects build jade` needs `IDF_PATH`) |
| coldcard | a built simulator and `<checkout>/ENV/bin/python`; on Apple Silicon Homebrew `libsecp256k1` (override with `PYSECP_SO`) |
| seedsigner | `pip install -r <seedsigner>/requirements.txt` into `.venv` |
| caravan | `npm ci && npx turbo build --filter=@caravan/psbt...` in the checkout |
| spdk | `sp-interop projects build spdk` (builds this repo's `spdk-cli/`, `spdk-coordinator/` and `tx-verify/`) |
| btclib | `sp-interop projects build btclib` (a venv inside the btclib-wallet checkout) |
| sparrow | a JDK; `projects build sparrow` builds `sparrow-coordinator/` |
| krux | the `vendor/embit` submodule only; its signer runs headless in a separate process |
| psbt-spec | optional judge: `cargo build --release --manifest-path rust/Cargo.toml` in the checkout |

The regtest chain backend (`--chain regtest`) also needs `bitcoind` and `bitcoin-cli`.

## Workflows

```sh
# Vectors: who passes, and what a vector change breaks
sp-interop vectors run --markdown
sp-interop vectors run --vectors bips@NEW --compare bips@OLD --role judge
sp-interop vectors run --provider coldcard,jade       # the sign vectors on real firmware

# Interop: real chains, checked by every judge, the script verifier and the receivers
sp-interop interop run --coordinator btclib --signer coldcard --signer jade --finalizer spdk --receiver spdk
sp-interop interop run cases/pinned/bip375-coldcard-jade-two-way.yaml
sp-interop interop gate --project jade                # pairwise cases for one project
sp-interop interop export-finding REPORT CASE --format bip-vector

# Projects: what each provider actually runs
sp-interop projects status
sp-interop projects switch jade my-branch --build
```

Every run writes `artifacts/runs/<run_id>/report.json`. Exit 0 means clean or every
finding matches a rule in `findings.yaml`, 1 means an unmatched finding or a failing
cell, 2 means a configuration problem and nothing ran.

See [docs/contract.md](docs/contract.md) for the commands, report schemas and provider
rules, [docs/runbook.md](docs/runbook.md) for device setup and gotchas, and
[docs/vector-impact-plan.md](docs/vector-impact-plan.md) for the vector impact tools.

## Desktop app

Run `just ui` (or `sp-interop ui`) to open the native macOS window, or
`just install-app` to put `BIP375 Interop.app` in `~/Applications`. The app runs the
same `vectors`, `interop`, and `projects` CLI workflows and reads the same JSON
reports. See [the desktop UI guide](docs/gui_runbook.md).

## Layout

- `providers/*.yaml`: one manifest per project (checkout, launch, roles, features).
- `src/sp_interop/providers/`: the provider shims. A shim reports only what its
  upstream project does; it never adds validation of its own.
- `src/sp_interop/adapters/`: device and coordinator plumbing (Coldcard and Jade
  workers, the btclib, Caravan, Sparrow and SPDK coordinator helpers).
- `src/sp_interop/vectors.py`, `hops.py`, `projects.py`: the three workflows.
- `src/sp_interop/core/psbt_maps.py`: PSBTv2 parser and strict additive merge, the
  boundary between untrusted signer contributions.
- `cases/`: interop case specs; `cases/pinned/` holds the regression set.
- `findings.yaml`: known findings, matched by rule.
- `spdk-cli/`, `spdk-coordinator/`, `tx-verify/`, `sparrow-coordinator/`: the harness's
  own wrappers around project code.

## Known issues

- TODO: SeedSigner's pinned embit fork ignores each input's own
  `PSBT_IN_SIGHASH_TYPE` when signing a BIP-376 sp-spend input
  (`SilentPaymentsPSBT._sign_sp_spends` / `sign_input_with_sp_tweak` never
  passes the input's declared sighash through, unlike the ordinary per-input
  `PSBT.sign_with` path, which does). It always signs SIGHASH_DEFAULT
  regardless of what the PSBT requests. Harmless on-chain (DEFAULT and ALL are
  consensus-equivalent for taproot), but worth reporting upstream to
  SeedSigner/embit.
