"""Build a profile's checkouts by running each one's plan_build."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable

from ..adapters import (
    BtclibAdapter, CaravanAdapter, ColdcardAdapter, JadeAdapter, SeedSignerAdapter,
    SparrowCoordinatorAdapter, SpdkAdapter, SpdkCoordinatorAdapter,
)
from ..adapters.base import CommandPlan, Runner, execute_plan
from ..adapters.sparrow import sparrow_coordinator_jar
from ..adapters.spdk import _cargo_target_dir, spdk_cli_binary, spdk_coordinator_binary
from .errors import InteropError
from .models import HarnessConfig
from .stamp import Source, StampError, record, spdk_locked_revisions


class BuildError(InteropError):
    pass


def _embit(path: Path) -> tuple[CommandPlan, ...]:
    # Editable, so the embit shim imports embit from its checkout.
    return (CommandPlan("embit-install", (sys.executable, "-m", "pip", "install", "-q", "-e", "."), path),)


# tx-verify has no external checkout (it only pulls crates.io dependencies),
# so it can be built standalone or alongside spdk.
_REPO = Path(__file__).resolve().parents[3]
_TX_VERIFY_DIR = _REPO / "tx-verify"


def _tx_verify() -> tuple[CommandPlan, ...]:
    env = {"CARGO_TARGET_DIR": str(_cargo_target_dir(_TX_VERIFY_DIR))}
    return (CommandPlan("tx-verify-build", ("cargo", "build", "--release"), _TX_VERIFY_DIR, env=env),)


def _rust_psbt_path(config: HarnessConfig) -> Path | None:
    checkout = config.checkouts.get("rust-psbt")
    if checkout is not None and (checkout.path / "Cargo.toml").is_file():
        return checkout.path
    return None


def _spdk_plans(path: Path, config: HarnessConfig | None = None) -> tuple[CommandPlan, ...]:
    rust_psbt = _rust_psbt_path(config) if config is not None else None
    return (
        SpdkAdapter(path, rust_psbt_dir=rust_psbt).plan_build()
        + SpdkCoordinatorAdapter(path, rust_psbt_dir=rust_psbt).plan_build()
        + _tx_verify()
    )


def _psbt_spec(path: Path) -> tuple[CommandPlan, ...]:
    return (
        CommandPlan(
            "psbt-spec-build",
            ("cargo", "build", "--release", "--manifest-path", "rust/Cargo.toml"),
            path,
        ),
    )


_PLANS = {
    "coldcard": lambda path, _cfg: ColdcardAdapter(path).plan_build(),
    "jade": lambda path, _cfg: JadeAdapter(path, require_build=False).plan_build(),
    "seedsigner": lambda path, _cfg: SeedSignerAdapter(path).plan_build(),
    "caravan": lambda path, _cfg: CaravanAdapter(path).plan_build(),
    "spdk": _spdk_plans,
    "btclib": lambda path, _cfg: BtclibAdapter(path).plan_build(),
    "embit": lambda path, _cfg: _embit(path),
    "sparrow": lambda path, _cfg: SparrowCoordinatorAdapter(path).plan_build(),
    "psbt-spec": lambda path, _cfg: _psbt_spec(path),
}

BUILDABLE = frozenset((*_PLANS.keys(), "tx-verify"))


def plan_builds(config: HarnessConfig, only: Iterable[str] = ()) -> list[tuple[str, tuple[CommandPlan, ...]]]:
    names = list(only) or list(config.checkouts)
    unknown = [name for name in names if name != "tx-verify" and name not in config.checkouts]
    if unknown:
        raise BuildError(f"not in this profile: {', '.join(unknown)}")
    if "jade" in names and not os.environ.get("IDF_PATH"):
        raise BuildError("jade: IDF_PATH must name an ESP-IDF checkout (its export.sh sets up the build)")
    planned: list[tuple[str, tuple[CommandPlan, ...]]] = []
    for name in names:
        if name == "tx-verify":
            planned.append((name, _tx_verify()))
        elif name in _PLANS:
            planned.append((name, _PLANS[name](config.checkouts[name].path, config)))
    return planned


def _tx_verify_binary() -> Path:
    return _cargo_target_dir(_TX_VERIFY_DIR) / "release/tx-verify"


def _git_head(repo: Path) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _record_stamps(name: str, config: HarnessConfig) -> None:
    """Stamp each artifact this checkout's build just produced (see stamp.py)."""

    target_dir = _cargo_target_dir(_TX_VERIFY_DIR)
    if name == "spdk":
        spdk_path = config.checkouts["spdk"].path
        rust_psbt_path = _rust_psbt_path(config)
        revisions = spdk_locked_revisions(_REPO / "spdk-cli" / "Cargo.lock")
        spdk_rev = _git_head(spdk_path)
        if spdk_rev:
            revisions["spdk"] = spdk_rev
        revisions["spdk_mode"] = "local"
        if rust_psbt_path is not None:
            rust_psbt_rev = _git_head(rust_psbt_path)
            if rust_psbt_rev:
                revisions["rust-psbt"] = rust_psbt_rev
            revisions["rust_psbt_mode"] = "local"
        for crate in ("spdk-cli", "spdk-coordinator"):
            binary = target_dir / "release" / crate
            if not binary.is_file():
                binary = spdk_cli_binary() if crate == "spdk-cli" else spdk_coordinator_binary()
            sources = {"crate": Source(_REPO, (crate,)), "checkout": _spdk_checkout(config)}
            if rust_psbt_path is not None:
                sources["rust_psbt"] = Source(
                    rust_psbt_path, (), " in the rust-psbt checkout",
                    " (rust-psbt is a local development build)",
                )
            if binary.parent.is_dir():
                record(binary, sources, revisions)
        tx_bin = _tx_verify_binary()
        if tx_bin.parent.is_dir():
            repo_rev = _git_head(_REPO)
            record(tx_bin, {"crate": Source(_REPO, ("tx-verify",))},
                   {"repo": repo_rev} if repo_rev else None)
    elif name == "tx-verify":
        tx_bin = _tx_verify_binary()
        if tx_bin.parent.is_dir():
            repo_rev = _git_head(_REPO)
            record(tx_bin, {"crate": Source(_REPO, ("tx-verify",))},
                   {"repo": repo_rev} if repo_rev else None)
    elif name == "coldcard":
        path = config.checkouts[name].path
        rev = _git_head(path)
        record(path / "unix" / "coldcard-mpy", {"checkout": Source(path)},
               {"checkout": rev} if rev else None)
    elif name == "jade":
        path = config.checkouts[name].path
        rev = _git_head(path)
        record(path / "build" / "flash_image.bin", {"checkout": Source(path)},
               {"checkout": rev} if rev else None)
    elif name == "caravan":
        path = config.checkouts[name].path
        dist = path / "packages" / "caravan-psbt" / "dist" / "index.js"
        if dist.parent.is_dir():
            rev = _git_head(path)
            record(dist, {"checkout": Source(path, ("packages/caravan-psbt",))},
                   {"checkout": rev} if rev else None)
    elif name == "sparrow":
        path = config.checkouts[name].path
        jar = sparrow_coordinator_jar()
        if jar.parent.is_dir():
            rev = _git_head(path)
            record(jar, {"crate": Source(_REPO, ("sparrow-coordinator",)),
                         "checkout": Source(path, ("drongo",))},
                   {"checkout": rev} if rev else None)
    elif name == "psbt-spec":
        path = config.checkouts[name].path
        binary = path / "rust" / "target" / "release" / "psbt-spec"
        if binary.parent.is_dir():
            rev = _git_head(path)
            record(binary, {"checkout": Source(path)},
                   {"checkout": rev} if rev else None)


def _spdk_checkout(config: HarnessConfig) -> Source:
    return Source(config.checkouts["spdk"].path, (), " in the spdk checkout",
                  " (spdk is a local development build)")


def _run_plan_streaming(
    name: str,
    plan: CommandPlan,
    on_line: Callable[[str, str, str], None],
) -> tuple[int, list[str]]:
    env = os.environ.copy()
    env["PWD"] = str(plan.cwd)
    env.update(plan.env)
    proc = subprocess.Popen(
        list(plan.argv),
        cwd=plan.cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail: list[str] = []
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.rstrip("\r\n")
        on_line(name, plan.name, line)
        tail.append(line)
        if len(tail) > 40:
            tail = tail[-40:]
    proc.wait()
    return proc.returncode, tail


def build(
    config: HarnessConfig,
    only: Iterable[str] = (),
    runner: Runner = subprocess.run,
    *,
    on_line: Callable[[str, str, str], None] | None = None,
    quiet: bool = False,
) -> list[str]:
    """Run every step in order; stop at the first failure with its output."""

    steps = []
    for name, plans in plan_builds(config, only):
        for plan in plans:
            if not quiet:
                print(f"== {name}: {plan.name}", file=sys.stderr, flush=True)
            if on_line is not None and runner is subprocess.run:
                returncode, tail_lines = _run_plan_streaming(name, plan, on_line)
                if returncode != 0:
                    tail = "\n".join(tail_lines[-20:])
                    raise BuildError(f"{name}: {plan.name} failed ({returncode}):\n{tail}")
            else:
                result = execute_plan(plan, runner, check=False)
                if on_line is not None:
                    for raw_line in (result.stdout + result.stderr).splitlines():
                        on_line(name, plan.name, raw_line)
                if result.returncode != 0:
                    tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-20:])
                    raise BuildError(f"{name}: {plan.name} failed ({result.returncode}):\n{tail}")
            steps.append(plan.name)
        try:
            _record_stamps(name, config)
        except StampError:
            # Non-git scratch directories in tests may not be stampable; build still succeeded.
            pass
    return steps
