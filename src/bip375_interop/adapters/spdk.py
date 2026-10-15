"""Adapter for spdk's rust-psbt-based finalizer as an independent validator.

spdk has no signer, so it never joins a round. It re-parses every PSBT
snapshot a run wrote through rust-psbt's own Finalizer, miniscript
interpreter (real Schnorr/ECDSA signature verification), and Extractor --
no embit involved anywhere in this path. Unlike Caravan's structural-only
check, this requires a fully signed PSBT, so it is only meaningful against
a run's later, signed snapshots (in particular ``final.psbt``).

The wrapper binary (``spdk-cli/`` at the repo root) is part of this harness,
same split as ``caravan_validate.cjs`` (an in-repo script) vs. Caravan's own
checkout -- the cryptography lives externally, the glue code lives here.
``checkout_dir`` names the *external* spdk checkout (see ``interop.yaml``'s
``spdk`` entry): it is tracked for dirty-checkout purposes, but the binary
is built from ``spdk-cli/Cargo.toml``'s git dependency, pinned by ``rev`` to
the same commit, and run from this repo's own ``spdk-cli/``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Sequence

from bip375_interop.adapters.base import CommandPlan, Runner, execute_plan, require_checkout
from bip375_interop.errors import InteropError

_CRATE_DIR = Path(__file__).resolve().parents[3] / "spdk-cli"


def spdk_cli_binary(crate_dir: Path = _CRATE_DIR) -> Path:
    """Where ``cargo build --release`` in ``crate_dir`` puts spdk-cli."""

    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return (Path(target_dir) if target_dir else crate_dir / "target") / "release/spdk-cli"

_COORDINATOR_CRATE_DIR = Path(__file__).resolve().parents[3] / "spdk-coordinator"


def spdk_coordinator_binary(crate_dir: Path = _COORDINATOR_CRATE_DIR) -> Path:
    """Where ``cargo build --release`` in ``crate_dir`` puts spdk-coordinator."""

    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return (Path(target_dir) if target_dir else crate_dir / "target") / "release/spdk-coordinator"


class SpdkCoordinatorError(InteropError):
    """spdk-coordinator failed during creation, resolution, or finalization."""


class SpdkValidationError(InteropError):
    """spdk-cli rejected at least one PSBT snapshot."""


class SpdkAdapter:
    backend = "spdk"
    # finalize() requires a fully signed PSBT; unlike Caravan's structural-only
    # check, running this against an unresolved intermediate snapshot would
    # legitimately (and uninformatively) fail every time.
    snapshot_glob = "final.psbt"

    def __init__(
        self,
        checkout_dir: str | Path,
        *,
        crate_dir: str | Path | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        # This is the external spdk *library* checkout, not where the CLI
        # binary lives -- see the module docstring.
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("psbt/Cargo.toml",))
        self.crate_dir = Path(crate_dir).resolve() if crate_dir is not None else _CRATE_DIR
        self.binary = spdk_cli_binary(self.crate_dir)
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        return (
            CommandPlan("spdk-cli-build", ("cargo", "build", "--release"), self.crate_dir),
        )

    def plan_validate(self, psbt_paths: Sequence[Path]) -> CommandPlan:
        return CommandPlan(
            "spdk-validate",
            (str(self.binary), *(str(path.resolve()) for path in psbt_paths)),
            self.crate_dir,
        )

    def plan_extract(self, in_path: Path, finalized_path: Path, tx_path: Path) -> CommandPlan:
        return CommandPlan(
            "spdk-extract",
            (
                str(self.binary),
                "--finalized-psbt",
                str(finalized_path.resolve()),
                "--raw-tx",
                str(tx_path.resolve()),
                str(in_path.resolve()),
            ),
            self.crate_dir,
        )

    def extract(self, in_path: Path, finalized_path: Path, tx_path: Path) -> dict:
        """Independently finalize, verify and write the PSBT and transaction."""

        if not self.binary.is_file():
            raise SpdkValidationError(f"spdk: {self.binary} is not built")
        try:
            result = execute_plan(
                self.plan_extract(in_path, finalized_path, tx_path), self._runner, check=False
            )
        except OSError as exc:
            raise SpdkValidationError(f"spdk extraction failed: {exc}") from exc
        if result.returncode != 0:
            raise SpdkValidationError(f"spdk extractor crashed: {result.stderr.strip()}")
        try:
            results = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        except json.JSONDecodeError as exc:
            raise SpdkValidationError("spdk extractor returned invalid JSON") from exc
        if (
            len(results) != 1
            or not isinstance(results[0], dict)
            or results[0].get("file") != str(in_path.resolve())
            or type(results[0].get("ok")) is not bool
            or "error" not in results[0]
        ):
            raise SpdkValidationError("spdk extractor must return exactly one result for the input")
        verdict = results[0]
        if not verdict["ok"]:
            raise SpdkValidationError(f"spdk rejected {in_path.name}: {verdict['error']}")
        if verdict["error"] is not None:
            raise SpdkValidationError("spdk extractor returned an inconsistent success result")
        for output in (finalized_path, tx_path):
            if not output.resolve().is_file():
                raise SpdkValidationError(f"spdk extractor did not write {output}")
        return verdict

    def validate(self, psbt_paths: Sequence[Path]) -> list[dict]:
        """Validate snapshots; return per-file results or raise on any rejection."""

        if not self.binary.is_file():
            raise SpdkValidationError(
                f"spdk: {self.binary} is not built (run cargo build --release "
                f"in {self.crate_dir})"
            )
        result = execute_plan(self.plan_validate(psbt_paths), self._runner, check=False)
        if result.returncode != 0:
            raise SpdkValidationError(f"spdk validator crashed: {result.stderr.strip()}")
        results = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        failures = [item for item in results if not item["ok"]]
        if failures:
            detail = "; ".join(f"{Path(item['file']).name}: {item['error']}" for item in failures)
            raise SpdkValidationError(f"spdk rejected {len(failures)} PSBT(s): {detail}")
        return results


class SpdkCoordinatorAdapter:
    backend = "spdk-coordinator"
    role = "coordinator"
    def __init__(
        self,
        checkout_dir: str | Path,
        *,
        crate_dir: str | Path | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("psbt/Cargo.toml",))
        self.crate_dir = Path(crate_dir).resolve() if crate_dir is not None else _COORDINATOR_CRATE_DIR
        self.binary = spdk_coordinator_binary(self.crate_dir)
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        return (
            CommandPlan("spdk-coordinator-build", ("cargo", "build", "--release"), self.crate_dir),
        )

    def plan_create(self, manifest_path: Path, out_path: Path) -> CommandPlan:
        return CommandPlan(
            "spdk-coordinator-create",
            (str(self.binary), "create", str(manifest_path.resolve()), str(out_path.resolve())),
            self.crate_dir,
        )

    def plan_resolve(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> CommandPlan:
        return CommandPlan(
            "spdk-coordinator-resolve",
            (
                str(self.binary),
                "resolve",
                str(config_path.resolve()),
                str(in_path.resolve()),
                str(out_path.resolve()),
            ),
            self.crate_dir,
        )

    def plan_finalize(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> CommandPlan:
        return CommandPlan(
            "spdk-coordinator-finalize",
            (
                str(self.binary),
                "finalize",
                str(config_path.resolve()),
                str(in_path.resolve()),
                str(out_path.resolve()),
            ),
            self.crate_dir,
        )

    def create(self, manifest_path: Path, out_path: Path) -> None:
        if not self.binary.is_file():
            raise SpdkCoordinatorError(
                f"spdk-coordinator: {self.binary} is not built (run cargo build --release "
                f"in {self.crate_dir})"
            )
        result = execute_plan(self.plan_create(manifest_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise SpdkCoordinatorError(f"spdk-coordinator create failed: {result.stderr.strip()}")

    def resolve(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> None:
        if not self.binary.is_file():
            raise SpdkCoordinatorError(
                f"spdk-coordinator: {self.binary} is not built (run cargo build --release "
                f"in {self.crate_dir})"
            )
        result = execute_plan(
            self.plan_resolve(config_path, in_path, out_path),
            self._runner,
            check=False,
        )
        if result.returncode != 0:
            raise SpdkCoordinatorError(f"spdk-coordinator resolve failed: {result.stderr.strip()}")

    def finalize(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> None:
        if not self.binary.is_file():
            raise SpdkCoordinatorError(
                f"spdk-coordinator: {self.binary} is not built (run cargo build --release "
                f"in {self.crate_dir})"
            )
        result = execute_plan(
            self.plan_finalize(config_path, in_path, out_path),
            self._runner,
            check=False,
        )
        if result.returncode != 0:
            raise SpdkCoordinatorError(f"spdk-coordinator finalize failed: {result.stderr.strip()}")
