"""Adapter for spdk's rust-psbt-based finalizer, extractor, and coordinator.

spdk re-parses PSBT snapshots through rust-psbt's Finalizer, miniscript
interpreter (Schnorr and ECDSA signature verification), and spdk's Extractor.
No embit is involved in this path.

The wrapper binaries (``spdk-cli/`` and ``spdk-coordinator/`` at the repo root)
belong to this repository while the cryptography lives in the external spdk
checkout. ``checkout_dir`` names the external spdk checkout tracked for
provenance and dirty-checkout checks.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Sequence

from ..core.errors import InteropError
from .base import CommandPlan, Runner, execute_plan, require_checkout

_CRATE_DIR = Path(__file__).resolve().parents[3] / "spdk-cli"


def _cargo_target_dir(crate_dir: Path) -> Path:
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return Path(target_dir) if target_dir else Path.home() / "work/rust-target"


def spdk_cli_binary(crate_dir: Path = _CRATE_DIR) -> Path:
    """Where ``cargo build --release`` in ``crate_dir`` puts spdk-cli."""

    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return (Path(target_dir) if target_dir else crate_dir / "target") / "release/spdk-cli"


_COORDINATOR_CRATE_DIR = Path(__file__).resolve().parents[3] / "spdk-coordinator"


def spdk_coordinator_binary(crate_dir: Path = _COORDINATOR_CRATE_DIR) -> Path:
    """Where ``cargo build --release`` in ``crate_dir`` puts spdk-coordinator."""

    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return (Path(target_dir) if target_dir else crate_dir / "target") / "release/spdk-coordinator"


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def spdk_patch_args(
    crate_dir: Path,
    spdk_checkout: Path,
    rust_psbt_checkout: Path | None = None,
) -> tuple[str, ...]:
    """Cargo ``--config`` patch overrides to build against local spdk (and rust-psbt) checkouts.

    Reads the git URLs declared in ``crate_dir/Cargo.toml`` so tracked manifests never need
    to be edited.
    """

    manifest_path = crate_dir / "Cargo.toml"
    if not manifest_path.is_file():
        return ()
    try:
        with manifest_path.open("rb") as fh:
            deps = tomllib.load(fh).get("dependencies", {})
    except (OSError, tomllib.TOMLDecodeError):
        return ()
    if not isinstance(deps, dict):
        return ()
    args: list[str] = []
    for dep_name in ("psbt", "silentpayments", "spdk-wallet"):
        spec = deps.get(dep_name)
        if isinstance(spec, dict) and isinstance(spec.get("git"), str):
            local_crate = spdk_checkout / dep_name
            if (local_crate / "Cargo.toml").is_file():
                url = _toml_escape(spec["git"])
                local_path = _toml_escape(str(local_crate.resolve()))
                args.extend(["--config", f'patch."{url}".{dep_name}.path="{local_path}"'])
    if rust_psbt_checkout is not None and (rust_psbt_checkout / "Cargo.toml").is_file():
        psbt_v2 = deps.get("psbt-v2")
        if isinstance(psbt_v2, dict) and isinstance(psbt_v2.get("git"), str):
            url = _toml_escape(psbt_v2["git"])
            local_path = _toml_escape(str(rust_psbt_checkout.resolve()))
            args.extend(["--config", f'patch."{url}".psbt-v2.path="{local_path}"'])
    return tuple(args)


class SpdkCoordinatorError(InteropError):
    """spdk-coordinator failed during creation, resolution, or finalization."""


class SpdkValidationError(InteropError):
    """spdk-cli rejected at least one PSBT snapshot."""


class SpdkAdapter:
    backend = "spdk"
    snapshot_glob = "final.psbt"

    def __init__(
        self,
        checkout_dir: str | Path,
        *,
        crate_dir: str | Path | None = None,
        rust_psbt_dir: str | Path | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("psbt/Cargo.toml",))
        self.crate_dir = Path(crate_dir).resolve() if crate_dir is not None else _CRATE_DIR
        self.rust_psbt_dir = Path(rust_psbt_dir).resolve() if rust_psbt_dir is not None else None
        self.binary = spdk_cli_binary(self.crate_dir)
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        patch_args = spdk_patch_args(self.crate_dir, self.checkout_dir, self.rust_psbt_dir)
        env = {"CARGO_TARGET_DIR": str(_cargo_target_dir(self.crate_dir))}
        return (
            CommandPlan(
                "spdk-cli-build",
                ("cargo", "build", "--release", *patch_args),
                self.crate_dir,
                env=env,
            ),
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
        rust_psbt_dir: str | Path | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("psbt/Cargo.toml",))
        self.crate_dir = Path(crate_dir).resolve() if crate_dir is not None else _COORDINATOR_CRATE_DIR
        self.rust_psbt_dir = Path(rust_psbt_dir).resolve() if rust_psbt_dir is not None else None
        self.binary = spdk_coordinator_binary(self.crate_dir)
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        patch_args = spdk_patch_args(self.crate_dir, self.checkout_dir, self.rust_psbt_dir)
        env = {"CARGO_TARGET_DIR": str(_cargo_target_dir(self.crate_dir))}
        return (
            CommandPlan(
                "spdk-coordinator-build",
                ("cargo", "build", "--release", *patch_args),
                self.crate_dir,
                env=env,
            ),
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
