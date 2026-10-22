"""Build a profile's checkouts by running each one's plan_build."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable

from .adapters import (
    BtclibAdapter, CaravanAdapter, ColdcardAdapter, JadeAdapter, SeedSignerAdapter, SpdkAdapter,
    SpdkCoordinatorAdapter, SparrowCoordinatorAdapter,
)
from .adapters.base import CommandPlan, Runner, execute_plan
from .adapters.spdk import spdk_cli_binary, spdk_coordinator_binary
from .errors import InteropError
from .models import HarnessConfig
from .stamp import Source, record, spdk_locked_revisions

# The binaries scripts/musig2-regtest.sh runs (see SP_DEMO_BIN).
SP_DEMO_BINS = ("build_round1", "finalize", "broadcast_final", "verify_onchain")


class BuildError(InteropError):
    pass


def _silent_pay(path: Path) -> tuple[CommandPlan, ...]:
    bins = [arg for name in SP_DEMO_BINS for arg in ("--bin", name)]
    return (CommandPlan("sp-demo-build", ("cargo", "build", "--release", "--locked", "-p", "sp-demo", *bins), path),)


def _embit(path: Path) -> tuple[CommandPlan, ...]:
    # Editable, so preflight sees embit imported from its checkout.
    return (CommandPlan("embit-install", (sys.executable, "-m", "pip", "install", "-q", "-e", "."), path),)


# tx-verify has no external checkout (it only pulls crates.io dependencies),
# so it rides along with the "spdk" profile entry below rather than getting
# its own checkout key.
_TX_VERIFY_DIR = Path(__file__).resolve().parents[2] / "tx-verify"


def _tx_verify() -> tuple[CommandPlan, ...]:
    return (CommandPlan("tx-verify-build", ("cargo", "build", "--release"), _TX_VERIFY_DIR),)


_PLANS = {
    "coldcard": lambda path: ColdcardAdapter(path).plan_build(),
    "jade": lambda path: JadeAdapter(path, require_build=False).plan_build(),
    "seedsigner": lambda path: SeedSignerAdapter(path).plan_build(),
    "caravan": lambda path: CaravanAdapter(path).plan_build(),
    "spdk": lambda path: SpdkAdapter(path).plan_build() + SpdkCoordinatorAdapter(path).plan_build() + _tx_verify(),
    "btclib": lambda path: BtclibAdapter(path).plan_build(),
    "silent-pay": _silent_pay,
    "embit": _embit,
    "sparrow": lambda path: SparrowCoordinatorAdapter(path).plan_build(),
}


def plan_builds(config: HarnessConfig, only: Iterable[str] = ()) -> list[tuple[str, tuple[CommandPlan, ...]]]:
    names = list(only) or list(config.checkouts)
    unknown = [name for name in names if name not in config.checkouts]
    if unknown:
        raise BuildError(f"not in this profile: {', '.join(unknown)}")
    if "jade" in names and not os.environ.get("IDF_PATH"):
        raise BuildError("jade: IDF_PATH must name an ESP-IDF checkout (its export.sh sets up the build)")
    return [(name, _PLANS[name](config.checkouts[name].path)) for name in names if name in _PLANS]


_REPO = Path(__file__).resolve().parents[2]


def _tx_verify_binary() -> Path:
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    return (Path(target_dir) if target_dir else _TX_VERIFY_DIR / "target") / "release/tx-verify"


def _record_stamps(name: str, config: HarnessConfig) -> None:
    """Stamp each artifact this checkout's build just produced (see stamp.py)."""

    if name == "spdk":
        # A local development build patches spdk in, so both crates depend on the checkout.
        revisions = spdk_locked_revisions(_REPO / "spdk-cli" / "Cargo.lock")
        local = revisions.get("spdk") == "local"
        for crate, binary in (("spdk-cli", spdk_cli_binary()),
                              ("spdk-coordinator", spdk_coordinator_binary())):
            sources = {"crate": Source(_REPO, (crate,))}
            if local:
                sources["checkout"] = _spdk_checkout(config)
            record(binary, sources, revisions)
        record(_tx_verify_binary(), {"crate": Source(_REPO, ("tx-verify",))})
    elif name == "coldcard":
        path = config.checkouts[name].path
        record(path / "unix" / "coldcard-mpy", {"checkout": Source(path)})
    elif name == "jade":
        path = config.checkouts[name].path
        record(path / "build" / "flash_image.bin", {"checkout": Source(path)})


def _spdk_checkout(config: HarnessConfig) -> Source:
    return Source(config.checkouts["spdk"].path, (), " in the spdk checkout",
                  " (spdk is a local development build)")


def build(config: HarnessConfig, only: Iterable[str] = (), runner: Runner = subprocess.run) -> list[str]:
    """Run every step in order; stop at the first failure with its output."""

    steps = []
    for name, plans in plan_builds(config, only):
        for plan in plans:
            print(f"== {name}: {plan.name}", file=sys.stderr, flush=True)
            result = execute_plan(plan, runner, check=False)
            if result.returncode != 0:
                tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-20:])
                raise BuildError(f"{name}: {plan.name} failed ({result.returncode}):\n{tail}")
            steps.append(plan.name)
        _record_stamps(name, config)
    return steps
