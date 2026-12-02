"""Test automatic compatibility decisions without writing to GitHub."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from shutil import copyfile
from subprocess import CalledProcessError, run

import pytest


ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location("compatibility", ROOT / ".github/scripts/compatibility.py")
compat = module_from_spec(SPEC)
SPEC.loader.exec_module(compat)
git_command = compat.command


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    checkout = tmp_path / "plugin"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    for path in (
        *compat.PACKAGE_FILES,
        Path("requirements.txt"),
        Path("webui.json"),
        Path("plugin.py"),
        Path("LICENSE"),
        Path("assets/icon.svg"),
        Path("assets/voice_presets.json"),
        Path("assets/volcengine_seed3_voices.json"),
        Path("assets/breeze_audio_tags.json"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(ROOT / path, path)
    outputs = {}
    monkeypatch.setattr(compat, "emit", lambda **kwargs: outputs.update(kwargs))
    monkeypatch.setattr(compat, "command", lambda *_: "a" * 40)
    monkeypatch.setattr(compat, "host_commit", lambda _: "b" * 40)
    return outputs


def upstream(monkeypatch, host, sdk, plugin):
    numbers = {compat.HOST_REPO: host, compat.SDK_REPO: sdk, compat.PLUGIN_REPO: plugin}
    monkeypatch.setattr(compat, "stable_release", lambda repo: {"version": numbers[repo], "tag": "v" + numbers[repo]})
    monkeypatch.setattr(compat, "host_releases", lambda: {host: "v" + host})


@pytest.mark.parametrize("patch", ["8", "9", "100"])
def test_same_host_series_does_not_release(workspace, monkeypatch, patch):
    manifest = compat.read_json(compat.MANIFEST)
    sdk = manifest["sdk"]["max_version"]
    major, minor, _ = compat.version(manifest["host_application"]["max_version"])
    upstream(monkeypatch, f"{major}.{minor}.{patch}", sdk, manifest["version"])
    compat.plan()
    assert workspace == {"run": False}
    assert compat.read_json(compat.MANIFEST) == manifest


@pytest.mark.parametrize("advance", ["host", "sdk"])
def test_release_only_widens_the_requested_upper_bound(workspace, monkeypatch, advance):
    manifest = compat.check()
    plugin = manifest["version"]
    host_major, host_minor, _ = compat.version(manifest["host_application"]["max_version"])
    sdk_major, sdk_minor, sdk_patch = compat.version(manifest["sdk"]["max_version"])
    host = f"{host_major}.{host_minor + int(advance == 'host')}.0"
    sdk = f"{sdk_major}.{sdk_minor}.{sdk_patch + int(advance == 'sdk')}"
    upstream(monkeypatch, host, sdk, plugin)
    compat.plan()
    proposal = workspace["proposal"]
    compat.apply_proposal(proposal)
    changed = compat.check()

    major, minor, patch = compat.version(plugin)
    assert changed["version"] == f"{major}.{minor}.{patch + 1}"
    assert changed["host_application"]["max_version"] == compat.host_series_max(host)
    assert changed["sdk"]["max_version"] == sdk
    for key in ("host_application", "sdk"):
        assert changed[key]["min_version"] == manifest[key]["min_version"]
    assert compat.read_json(compat.STATE)["release"] == changed["version"]

    workspace.clear()
    compat.plan()
    assert workspace["proposal"]["resume"] is True
    assert workspace["proposal"]["version"] == changed["version"]
    assert compat.read_json(compat.MANIFEST) == changed


def test_stale_main_cannot_publish_candidate(workspace, monkeypatch):
    manifest = compat.read_json(compat.MANIFEST)
    major, minor, _ = compat.version(manifest["host_application"]["max_version"])
    upstream(monkeypatch, f"{major}.{minor + 1}.0", manifest["sdk"]["max_version"], manifest["version"])
    compat.plan()
    proposal = workspace["proposal"]
    monkeypatch.setattr(compat, "command", lambda *_: "c" * 40)
    with pytest.raises(ValueError, match="tested main"):
        compat.publish(proposal)


@pytest.fixture
def bare_remote(workspace, monkeypatch, tmp_path):
    remote = tmp_path / "remote.git"
    git_command("git", "init", "--bare", str(remote))
    git_command("git", "init", "-b", "main")
    git_command("git", "add", "--", ".")
    git_command("git", "-c", "user.name=CI", "-c", "user.email=ci@example.test", "commit", "-m", "test: baseline")
    git_command("git", "remote", "add", "origin", str(remote))
    git_command("git", "push", "origin", "main")
    monkeypatch.setattr(compat, "command", git_command)
    return remote


def test_failed_release_retries_the_same_commit(workspace, monkeypatch, bare_remote):
    manifest = compat.read_json(compat.MANIFEST)
    host_major, host_minor, _ = compat.version(manifest["host_application"]["max_version"])
    upstream(monkeypatch, f"{host_major}.{host_minor + 1}.0", manifest["sdk"]["max_version"], manifest["version"])
    attempts = []

    def mock_github(args, **kwargs):
        if args[:3] == ["gh", "release", "create"]:
            assert "--verify-tag" in args
            target = git_command("git", "-C", str(bare_remote), "rev-parse", f"refs/tags/{args[3]}")
            attempts.append((args[3], target, kwargs["input"]))
            if len(attempts) == 1:
                raise CalledProcessError(1, args)
            return None
        return run(args, **kwargs)

    monkeypatch.setattr(compat.subprocess, "run", mock_github)
    compat.plan()
    proposal = workspace["proposal"]
    compat.apply_proposal(proposal)
    with pytest.raises(CalledProcessError):
        compat.publish(proposal)
    tested = git_command("git", "rev-parse", "HEAD")
    assert git_command("git", "ls-remote", "origin", "refs/heads/main").split()[0] == tested

    workspace.clear()
    compat.plan()
    resumed = workspace["proposal"]
    assert resumed["resume"] and resumed["base"] == tested
    compat.publish(resumed)
    assert attempts[0] == attempts[1]
    assert attempts[1][0:2] == ("v" + proposal["version"], tested)
    assert "Full Changelog" in attempts[1][2]


def test_competing_tag_keeps_remote_main_unchanged(workspace, monkeypatch, bare_remote):
    manifest = compat.read_json(compat.MANIFEST)
    host_major, host_minor, _ = compat.version(manifest["host_application"]["max_version"])
    upstream(monkeypatch, f"{host_major}.{host_minor + 1}.0", manifest["sdk"]["max_version"], manifest["version"])
    compat.plan()
    proposal = workspace["proposal"]
    tag_ref = f"refs/tags/v{proposal['version']}"
    base = proposal["base"]

    def push_with_collision(args, **kwargs):
        if args[:3] == ["git", "push", "--atomic"]:
            run(["git", "-C", str(bare_remote), "update-ref", tag_ref, base], check=True)
        if args[:3] == ["gh", "release", "create"]:
            pytest.fail("A release must never be created for the competing tag")
        return run(args, **kwargs)

    monkeypatch.setattr(compat.subprocess, "run", push_with_collision)
    compat.apply_proposal(proposal)
    with pytest.raises(CalledProcessError):
        compat.publish(proposal)
    assert git_command("git", "-C", str(bare_remote), "rev-parse", "refs/heads/main", tag_ref).splitlines() == [
        base,
        base,
    ]
