"""Adapter for Sparrow/Drongo coordinator in BIP-375 interop."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from bip375_interop.adapters.base import CommandPlan, Runner, execute_plan, require_checkout
from bip375_interop.errors import InteropError


class SparrowCoordinatorError(InteropError):
    """sparrow-coordinator failed during creation, resolution, or finalization."""


_COORDINATOR_DIR = Path(__file__).resolve().parents[3] / "sparrow-coordinator"


def sparrow_coordinator_jar(coordinator_dir: Path = _COORDINATOR_DIR) -> Path:
    target_jar = os.environ.get("SPARROW_COORDINATOR_JAR")
    if target_jar:
        return Path(target_jar)
    return coordinator_dir / "build/libs/sparrow-coordinator.jar"


class SparrowCoordinatorAdapter:
    backend = "sparrow-coordinator"
    role = "coordinator"

    def __init__(
        self,
        checkout_dir: str | Path,
        *,
        coordinator_dir: str | Path | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("drongo/build.gradle",))
        self.coordinator_dir = (
            Path(coordinator_dir).resolve() if coordinator_dir is not None else _COORDINATOR_DIR
        )
        require_checkout(self.coordinator_dir, ("build.gradle",))
        self.jar = sparrow_coordinator_jar(self.coordinator_dir)
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        gradlew = self.coordinator_dir / "gradlew"
        cmd = (str(gradlew), "jar") if gradlew.is_file() else ("gradle", "jar")
        return (
            CommandPlan(
                "sparrow-coordinator-build",
                cmd,
                self.coordinator_dir,
                env={"SPARROW_CHECKOUT": str(self.checkout_dir)},
            ),
        )

    def plan_create(self, manifest_path: Path, out_path: Path) -> CommandPlan:
        return CommandPlan(
            "sparrow-coordinator-create",
            (
                "java",
                "-jar",
                str(self.jar.resolve()),
                "create",
                str(manifest_path.resolve()),
                str(out_path.resolve()),
            ),
            self.coordinator_dir,
        )

    def plan_resolve(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> CommandPlan:
        return CommandPlan(
            "sparrow-coordinator-resolve",
            (
                "java",
                "-jar",
                str(self.jar.resolve()),
                "resolve",
                str(config_path.resolve()),
                str(in_path.resolve()),
                str(out_path.resolve()),
            ),
            self.coordinator_dir,
        )

    def plan_finalize(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> CommandPlan | None:
        # Sparrow/Drongo implements BIP-375 creation and output script resolution but
        # leaves input witness finalization unimplemented.
        # Delegated finalization is used instead.
        return None

    def create(self, manifest_path: Path, out_path: Path) -> None:
        if not self.jar.is_file():
            raise SparrowCoordinatorError(
                f"sparrow-coordinator: {self.jar} is not built (run ./gradlew jar in {self.coordinator_dir})"
            )
        result = execute_plan(self.plan_create(manifest_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise SparrowCoordinatorError(f"sparrow-coordinator create failed: {result.stderr.strip()}")

    def plan_judge(self, in_path: Path) -> CommandPlan:
        return CommandPlan(
            "sparrow-coordinator-judge",
            (
                "java",
                "-jar",
                str(self.jar.resolve()),
                "judge",
                str(in_path.resolve()),
            ),
            self.coordinator_dir,
        )

    def judge(self, in_path: Path) -> dict[str, str]:
        if not self.jar.is_file():
            raise SparrowCoordinatorError(
                f"sparrow-coordinator: {self.jar} is not built (run ./gradlew jar in {self.coordinator_dir})"
            )
        result = execute_plan(self.plan_judge(in_path), self._runner, check=False)
        if result.returncode != 0:
            raise SparrowCoordinatorError(f"sparrow-coordinator judge failed: {result.stderr.strip()}")
        import json

        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise SparrowCoordinatorError("sparrow-coordinator judge produced no output")
        return json.loads(lines[-1])

    def resolve(
        self,
        config_path: Path,
        in_path: Path,
        out_path: Path,
    ) -> None:
        raise SparrowCoordinatorError(
            "sparrow-coordinator resolve was removed: upstream Drongo has no coordinator-side "
            "ECDH share resolution API (only private-key Wallet.computeSilentPaymentOutputs)"
        )

