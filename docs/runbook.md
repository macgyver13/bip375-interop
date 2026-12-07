# Runbook

How to set up the projects that need more than a checkout, how to get real-firmware
feedback from Coldcard and Jade, and the gotchas that are not obvious from a failure.
Commands, report schemas and exit codes are in [contract.md](contract.md).

## Hardware signers

Coldcard and Jade run their real firmware, not a model of it:

- `coldcard` runs the Coldcard simulator (the unix MicroPython port of the firmware) as a
  headless worker. It needs a built simulator and the checkout's own venv at
  `<coldcard checkout>/ENV/bin/python`; the harness venv does not need `ckcc` or `hid`.
  `sp-interop projects build coldcard` runs the simulator build from Coldcard's README.
- `jade` boots `build/flash_image.bin` in `qemu-system-xtensa` (on `PATH` or under
  `~/.espressif/tools/qemu-xtensa/`) and talks to it over JadeAPI. `sp-interop projects
  build jade` needs `IDF_PATH` set to an ESP-IDF checkout.

Each device worker stays warm across requests and is restarted when the seed changes.
`sp-interop projects status` shows the revision each one runs and warns when a build is
missing a stamp or is older than the checkout.

## Real-firmware validation

Three ways to put a firmware build under test, fastest first. Times are from this
machine with both devices built.

1. Vector sign tasks on the devices (about 50 s for both):

   ```sh
   sp-interop vectors run --provider coldcard,jade --markdown
   ```

   Each `sign` / `fail_sign` vector is fed to the device unchanged. A device must sign
   the valid ones and refuse the invalid ones; a refused valid vector is `differs`, a
   signed invalid one is `fail`.

2. An end-to-end chain (about 16 s):

   ```sh
   sp-interop interop run --coordinator btclib --signer coldcard --signer jade \
       --finalizer spdk --receiver spdk
   ```

   Every PSBT a device returns is checked by every judge and the strict additive merge;
   the extracted transaction is script-verified and the receivers must find their
   outputs. `interop gate --project coldcard` runs the pairwise set for one device.

3. A firmware branch against the current one:

   ```sh
   sp-interop vectors run --provider coldcard --json          # note the report path (A)
   sp-interop projects switch coldcard my-branch --build
   sp-interop vectors run --provider coldcard --json          # report B
   sp-interop vectors diff A/report.json B/report.json --markdown
   ```

   `vectors run --compare-provider ID@REV` does this in one step for libraries, but it
   checks the old revision out into a temporary directory without building it, so it
   does not work for devices.

The pytest suite has device tests too (Coldcard and Jade providers driven through real
firmware, about 30 s). They skip by default:

```sh
SP_INTEROP_DEVICES=1 pytest -q -m device tests
```

The desktop app runs the same flows: tick Coldcard and Jade in the Vectors view, or pick
them as signers in Interop, Custom chain.

## Building SPDK against a development checkout

`spdk-cli` and `spdk-coordinator` pin spdk and rust-psbt by git revision. To test
local changes, copy `cargo-dev-patch.example.toml` to `cargo-dev-patch.toml`
(gitignored), set the paths, and rebuild both from their crate directories:

```bash
cd spdk-cli && CARGO_TARGET_DIR="$HOME/work/rust-target" cargo build --release --config ../cargo-dev-patch.toml
cd spdk-coordinator && CARGO_TARGET_DIR="$HOME/work/rust-target" cargo build --release --config ../cargo-dev-patch.toml
```

rust-psbt is patched too, because spdk and spdk-cli pin different rust-psbt
revisions and mixing them does not compile. The build rewrites both crates'
`Cargo.lock` to the local paths: do not commit those changes. While they stand,
reports name the build `spdk@local:<git describe of the spdk checkout>` and
`rust-psbt@local`. To return to the pins, restore both lockfiles and rebuild
without `--config`:

```bash
git checkout -- spdk-cli/Cargo.lock spdk-coordinator/Cargo.lock
cd spdk-cli && CARGO_TARGET_DIR="$HOME/work/rust-target" cargo build --release
cd spdk-coordinator && CARGO_TARGET_DIR="$HOME/work/rust-target" cargo build --release
```

## Known gotchas

- A Jade source change is not a Jade capability change until `build/flash_image.bin`
  is rebuilt. QEMU boots the compiled image and will boot a stale one without error.
  Rebuild with `sp-interop projects build jade`, or by hand:

  ```bash
  source <esp-idf checkout>/export.sh
  cd <jade checkout> && idf.py build
  ./main/qemu/make_flash_img.sh "$PWD/build/flash_image.bin" "$PWD/build/qemu_efuse.bin"
  ```

- The Coldcard simulator always runs on testnet: `testing/devtest/set_seed.py` sets
  the chain to XTN on every seed load, so it reports `tb1...` addresses on regtest. The
  witness program is the same; compare script bytes, not address strings.
- Device workers start in their own process group and the whole group is signalled on
  stop, so the simulator and QEMU do not outlive a run. If a run is killed hard, check
  for a leftover `qemu-system-xtensa` or `simulator.py`.
- A dirty checkout is refused unless `--allow-dirty` (or the app's toggle) is set, and a
  dirty run is not reproducible.
