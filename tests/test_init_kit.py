import json

import yaml

from sp_interop import cli

ALPHA, BETA, GAMMA = "a" * 40, "b" * 40, "c" * 40


def _repo(tmp_path, revisions=None):
    """Three checkouts: alpha and gamma are kit providers, beta is not. Nothing is cloned here;
    the sources point nowhere and the tests mock the fetch and build execution."""

    revisions = {"alpha": ALPHA, "beta": BETA, "gamma": GAMMA, **(revisions or {})}
    (tmp_path / "providers").mkdir()
    for name, kit in (("alpha", True), ("beta", False), ("gamma", True)):
        (tmp_path / f"providers/{name}.yaml").write_text(
            f"id: {name}\nname: {name}\nkind: library\nkit: {str(kit).lower()}\ncheckout: {name}\n"
            f"launch: {{module: fake{name}}}\nroles: [judge]\n")
    config = tmp_path / "interop.yaml"
    config.write_text(yaml.safe_dump({"checkouts": {
        name: {"path": f"/nowhere/{name}", "revision": rev} for name, rev in revisions.items()}}))
    (tmp_path / "sources.yaml").write_text(yaml.safe_dump({
        name: f"https://example.invalid/{name}.git" for name in revisions}))
    return config


def test_dry_run_plans_only_the_kit_checkouts(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    assert cli.main(["--config", str(config), "init", "--kit", "--dry-run"]) == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["fetch"] == [
        {"checkout": "alpha", "url": "https://example.invalid/alpha.git", "revision": ALPHA,
         "path": str((tmp_path / f".checkouts/alpha@{ALPHA[:12]}").resolve())},
        {"checkout": "gamma", "url": "https://example.invalid/gamma.git", "revision": GAMMA,
         "path": str((tmp_path / f".checkouts/gamma@{GAMMA[:12]}").resolve())},
    ]
    assert plan["build"] == ["alpha", "gamma"]
    assert not (tmp_path / ".checkouts").exists()
    assert not (tmp_path / "interop.fetched.yaml").exists()


def test_dry_run_in_place_plans_the_configured_paths(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    assert cli.main(["--config", str(config), "init", "--kit", "--dry-run", "--in-place"]) == 0

    plan = json.loads(capsys.readouterr().out)
    assert [step["path"] for step in plan["fetch"]] == [
        "/nowhere/alpha", "/nowhere/gamma",
    ]


def test_init_fetches_and_builds_only_the_kit(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    calls = {}

    def fake_fetch(config_path, sources_path, checkouts_dir, in_place, only):
        calls["fetch"] = (config_path, sources_path, checkouts_dir, in_place, tuple(only))
        return config_path, list(only)

    def fake_build(config_loaded, only):
        calls["build"] = tuple(only)
        return [f"{name}-built" for name in only]

    monkeypatch.setattr(cli, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "build", fake_build)

    assert cli.main(["--config", str(config), "init", "--kit"]) == 0

    assert calls == {
        "fetch": (config, tmp_path / "sources.yaml", tmp_path / ".checkouts", False, ("alpha", "gamma")),
        "build": ("alpha", "gamma"),
    }
    out = json.loads(capsys.readouterr().out)
    assert out == {"config": str(config), "fetched": ["alpha", "gamma"],
                   "built": ["alpha-built", "gamma-built"]}


def test_init_refuses_an_unpinned_kit_checkout(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path, revisions={"gamma": None})
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    assert cli.main(["--config", str(config), "init", "--kit", "--dry-run"]) == 2

    assert "gamma: needs a single pinned commit" in capsys.readouterr().err


def test_init_kit_checkout_missing_from_the_profile_is_a_setup_failure(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    (tmp_path / "providers/alpha.yaml").write_text(
        "id: alpha\nname: alpha\nkind: library\nkit: true\ncheckout: omega\n"
        "launch: {module: fakealpha}\nroles: [judge]\n")
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    assert cli.main(["--config", str(config), "init", "--kit", "--dry-run"]) == 2

    assert "not in this profile: omega" in capsys.readouterr().err
