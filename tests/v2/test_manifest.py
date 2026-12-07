import json
import sys
from pathlib import Path

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.models import Checkout, HarnessConfig
from sp_interop.manifest import ProviderManifest, Registry, missing_roles, rust_target
from sp_interop.roles import Role

REPO = Path(__file__).resolve().parents[2]

MANIFEST = {
    "id": "coldcard", "name": "Coldcard simulator", "kind": "device", "kit": False,
    "checkout": "coldcard",
    "launch": {"python": "harness", "module": "sp_interop.providers.coldcard", "env": {}},
    "roles": ["contribute", "resolve", "sign", "spend"],
    "features": ["per-input-share", "co-owner", "sighash-default", "bip376"],
}


def _config(**checkouts):
    return HarnessConfig(Path("artifacts"),
                         {name: Checkout(name, Path(path)) for name, path in checkouts.items()})


def _write(root: Path, name: str, text: str) -> None:
    (root / "providers").mkdir(exist_ok=True)
    (root / "providers" / f"{name}.yaml").write_text(text)


def test_manifest_parses():
    manifest = ProviderManifest.from_dict(MANIFEST)
    assert manifest.roles == (Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN, Role.SPEND)
    assert manifest.launch.module == "sp_interop.providers.coldcard"


@pytest.mark.parametrize("change,field", [
    ({"id": "Cold_Card"}, "id"),
    ({"kind": "toaster"}, "kind"),
    ({"roles": ["sign", "dance"]}, "roles"),
    ({"features": ["teleport"]}, "features"),
    ({"requires": "dist/index.js"}, "requires"),
    ({"launch": {"module": "x", "argv": ["y"]}}, "launch"),
    ({"launch": {"module": "x", "python": "pypy"}}, "launch.python"),
    ({"launch": {"argv": ["y"], "python": "harness"}}, "launch.python"),
    ({"extra": 1}, "extra"),
])
def test_manifest_validation_names_the_field(change, field):
    with pytest.raises(ConfigurationError, match=f"provider {field}:"):
        ProviderManifest.from_dict({**MANIFEST, **change})


def test_repo_manifests_load():
    registry = Registry.load(REPO, _config())
    assert {"btclib", "spdk", "coldcard", "jade", "seedsigner", "caravan", "sparrow", "embit",
            "bip375-reference", "tx-verify"} <= set(registry.providers)
    assert {e.manifest.id for e in registry.providers.values() if e.manifest.kit} >= {
        "btclib", "spdk", "bip375-reference"}


def test_registry_installed_state(tmp_path):
    checkout = tmp_path / "coldcard-firmware"
    checkout.mkdir()
    _write(tmp_path, "coldcard", "id: coldcard\nname: C\nkind: device\ncheckout: coldcard\n"
           "launch: {module: sp_interop.providers.coldcard}\nroles: [sign]\n")
    _write(tmp_path, "jade", "id: jade\nname: J\nkind: device\ncheckout: jade\n"
           "launch: {module: sp_interop.providers.jade}\nroles: [sign]\n")
    _write(tmp_path, "nothere", "id: nothere\nname: N\nkind: device\ncheckout: nothere\n"
           "launch: {module: sp_interop.providers.nothere}\nroles: [sign]\n")
    _write(tmp_path, "tool", "id: tool\nname: T\nkind: validator\ncheckout: null\n"
           "launch: {argv: ['{repo}/bin/tool', serve], env: {TOOL_HOME: '{repo}'}}\nroles: [judge]\n")
    config = _config(coldcard=checkout, jade=tmp_path / "missing")

    registry = Registry.load(tmp_path, config)
    assert registry.get("coldcard").reason == "launch target missing"
    assert registry.get("jade").reason == f"checkout missing: {tmp_path / 'missing'}"
    assert registry.get("nothere").reason == "checkout nothere not configured"
    assert registry.get("tool").reason == "launch target missing"

    module = tmp_path / "src/sp_interop/providers/coldcard.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/tool").write_text("")
    registry = Registry.load(tmp_path, config)
    assert [e.manifest.id for e in registry.installed()] == ["coldcard", "tool"]

    argv, cwd, env = registry.launch_argv_env(registry.get("coldcard").manifest)
    assert argv == [sys.executable, "-m", "sp_interop.providers.coldcard"]
    assert cwd == tmp_path
    assert env == {"PYTHONPATH": str(tmp_path / "src")}
    argv, _, env = registry.launch_argv_env(registry.get("tool").manifest)
    assert argv == [f"{tmp_path}/bin/tool", "serve"]
    assert env == {"TOOL_HOME": str(tmp_path)}


def test_requires_must_exist_in_the_checkout(tmp_path):
    checkout = tmp_path / "caravan"
    checkout.mkdir()
    _write(tmp_path, "caravan", "id: caravan\nname: C\nkind: app\ncheckout: caravan\n"
           "launch: {module: sp_interop.providers.caravan}\nrequires: [dist/index.js]\nroles: [judge]\n")
    module = tmp_path / "src/sp_interop/providers/caravan.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    config = _config(caravan=checkout)
    assert Registry.load(tmp_path, config).get("caravan").reason == (
        f"not built: {checkout / 'dist/index.js'} is missing")
    (checkout / "dist").mkdir()
    (checkout / "dist/index.js").write_text("")
    assert Registry.load(tmp_path, config).get("caravan").installed


def test_btclib_python_and_placeholders(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    btclib = tmp_path / "btclib-wallet"
    (btclib / ".venv/bin").mkdir(parents=True)
    _write(tmp_path, "btclib", "id: btclib\nname: B\nkind: library\ncheckout: btclib\n"
           "launch: {python: btclib, module: sp_interop.providers.btclib,"
           " env: {A: '{checkout}', B: '{rust_target}'}}\nroles: [judge]\n")
    module = tmp_path / "src/sp_interop/providers/btclib.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    registry = Registry.load(tmp_path, _config(btclib=btclib))
    assert registry.get("btclib").reason.startswith("btclib python missing")
    (btclib / ".venv/bin/python").write_text("")
    registry = Registry.load(tmp_path, _config(btclib=btclib))
    assert registry.get("btclib").installed
    argv, _, env = registry.launch_argv_env(registry.get("btclib").manifest)
    assert argv[0] == str(btclib / ".venv/bin/python")
    assert env == {"A": str(btclib), "B": str(tmp_path / "target"),
                   "PYTHONPATH": str(tmp_path / "src")}


def test_rust_target_default(monkeypatch):
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    assert rust_target() == Path.home() / "work/rust-target"


def test_duplicate_ids_are_rejected(tmp_path):
    text = "id: dup\nname: D\nkind: library\nlaunch: {module: x}\nroles: [judge]\n"
    _write(tmp_path, "a", text)
    _write(tmp_path, "b", text)
    with pytest.raises(ConfigurationError, match="declared twice"):
        Registry.load(tmp_path, _config())


def test_missing_roles():
    manifest = ProviderManifest.from_dict(MANIFEST)
    capabilities = {"operations": ["hello", "reset", "sp-contribute", "sp-resolve", "sp-sign"]}
    assert missing_roles(manifest, capabilities) == (Role.SPEND,)


@pytest.mark.parametrize("probe,reason", [
    ([sys.executable, "-c", "pass"], None),
    (["sp-interop-missing-runtime", "info"], "sp-interop-missing-runtime unavailable"),
    ([sys.executable, "-c", "raise SystemExit(1)"], f"{sys.executable} unavailable"),
])
def test_requires_command_must_exit_zero_for_installed(tmp_path, probe, reason):
    _write(tmp_path, "probed", "\n".join([
        "id: probed", "name: probed", "kind: validator", "kit: false", "checkout: null",
        f"launch: {json.dumps({'argv': [sys.executable]})}", "roles: [judge]", "features: []",
        f"requires_command: {json.dumps(probe)}",
    ]) + "\n")
    entry = Registry.load(tmp_path, _config()).get("probed")
    assert entry.installed is (reason is None)
    assert entry.reason == reason


def test_psbtlab_bridge_manifests_load_only_when_opted_in():
    default = Registry.load(REPO, _config())
    opted = Registry.load(REPO, _config(), include_psbtlab=True)
    assert not [provider_id for provider_id in default.providers if provider_id.startswith("psbtlab-")]
    assert {"psbtlab-rust-psbt-v2", "psbtlab-libwally"} <= set(opted.providers)
