"""Plan, validate and publish a compatibility patch from a tested main snapshot."""

from argparse import ArgumentParser
from pathlib import Path
from typing import Any, Dict, Tuple

import json
import os
import re
import subprocess


HOST_REPO = "Mai-with-u/MaiBot"
SDK_REPO = "Mai-with-u/maibot-plugin-sdk"
PLUGIN_REPO = "WhiteCloudOL/maimai-tts-plugin"
STATE = Path(".github/compatibility.json")
MANIFEST = Path("_manifest.json")
README = Path("README.md")
WEBUI = Path("webui/index.html")
CHANGELOG = Path("changelog.md")
PACKAGE_FILES = (MANIFEST, README, WEBUI, CHANGELOG, STATE)


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True, encoding="utf-8").strip()


def github(endpoint: str) -> Dict[str, Any]:
    return json.loads(command("gh", "api", endpoint))


def version(text: str) -> Tuple[int, int, int]:
    if not re.fullmatch(r"\d+\.\d+\.\d+", text):
        raise ValueError(f"Expected a stable three-part version, got {text!r}")
    major, minor, patch = map(int, text.split("."))
    return major, minor, patch


def host_series_max(text: str) -> str:
    major, minor, _ = version(text)
    return f"{major}.{minor}.99"


def stable_release(repository: str) -> Dict[str, str]:
    release = github(f"repos/{repository}/releases/latest")
    number = release["tag_name"].removeprefix("v")
    version(number)
    if release["draft"] or release["prerelease"]:
        raise ValueError(f"Expected a stable release of {repository}")
    return {"version": number, "tag": release["tag_name"]}


def host_commit(tag: str) -> str:
    ref = github(f"repos/{HOST_REPO}/commits/{tag}")["sha"]
    if not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("Invalid MaiBot release commit")
    return ref


def host_releases() -> Dict[str, str]:
    pages = json.loads(command("gh", "api", "--paginate", "--slurp", f"repos/{HOST_REPO}/releases?per_page=100"))
    return {
        release["tag_name"].removeprefix("v"): release["tag_name"]
        for page in pages
        for release in page
        if not release["draft"] and not release["prerelease"] and re.fullmatch(r"v?\d+\.\d+\.\d+", release["tag_name"])
    }


def read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def emit(**outputs: Any) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            stream.write(f"{key}={json.dumps(value, separators=(',', ':')) if not isinstance(value, str) else value}\n")


def plan() -> None:
    manifest, known = read_json(MANIFEST), read_json(STATE)
    current = manifest["version"]
    published = stable_release(PLUGIN_REPO)
    host, sdk = stable_release(HOST_REPO), stable_release(SDK_REPO)
    resume = known["release"] == current and version(current) > version(published["version"])
    updated = version(host["version"])[:2] > version(manifest["host_application"]["max_version"])[:2] or version(
        sdk["version"]
    ) > version(manifest["sdk"]["max_version"])
    if resume:
        releases = host_releases()
        host, sdk = {"version": known["host"], "tag": releases[known["host"]]}, {"version": known["sdk"]}
    elif not updated:
        print(f"MaiBot {host['version']} and SDK {sdk['version']} are within the current compatibility ceilings")
        emit(run=False)
        return
    elif current != published["version"]:
        raise ValueError(f"main version {current} differs from published {published['version']}")
    major, minor, patch = version(current)
    proposal = {
        "base": command("git", "rev-parse", "HEAD"),
        "version": current if resume else f"{major}.{minor}.{patch + 1}",
        "previous": published["tag"],
        "host": host["version"],
        "host_commit": host_commit(host["tag"]),
        "sdk": sdk["version"],
        "resume": resume,
    }
    emit(run=True, base=proposal["base"], proposal=proposal)


def apply_proposal(proposal: Dict[str, Any]) -> None:
    if not proposal or proposal["resume"]:
        return
    manifest = read_json(MANIFEST)
    previous = manifest["version"]
    number = proposal["version"]
    readme = README.read_text(encoding="utf-8").replace(f"Plugin {previous}", f"Plugin {number}")
    readme = readme.replace(f"Plugin-{previous}", f"Plugin-{number}").replace(f"/tag/v{previous}", f"/tag/v{number}")
    for label, key, field in (("MaiBot", "host_application", "host"), ("Plugin SDK", "sdk", "sdk")):
        bounds = manifest[key]
        low, old = bounds["min_version"], bounds["max_version"]
        upstream = host_series_max(proposal[field]) if field == "host" else proposal[field]
        new = max(old, upstream, key=version)
        bounds["max_version"] = new
        readme = readme.replace(f"{label} {low}–{old}", f"{label} {low}–{new}").replace(
            f"-{low}--{old}", f"-{low}--{new}"
        )

    manifest["version"] = number
    write_json(MANIFEST, manifest)
    README.write_text(readme, encoding="utf-8")
    html = WEBUI.read_text(encoding="utf-8")
    WEBUI.write_text(html.replace(f"MAIMAI TTS / {previous}", f"MAIMAI TTS / {number}"), encoding="utf-8")
    changes = CHANGELOG.read_text(encoding="utf-8")
    title, prior = changes.split("\n\n", 1)
    CHANGELOG.write_text(
        f"{title}\n\n## {number}\n\n### 主要功能\n\n"
        f"- 兼容性：更新 MaiBot {proposal['host']} 与插件 SDK {proposal['sdk']} 的版本支持。\n\n{prior}",
        encoding="utf-8",
    )
    write_json(STATE, {"host": proposal["host"], "sdk": proposal["sdk"], "release": number})


def check() -> Dict[str, Any]:
    manifest = read_json(MANIFEST)
    number = manifest["version"]
    version(number)
    readme = README.read_text(encoding="utf-8")
    for key, label in (("host_application", "MaiBot"), ("sdk", "Plugin SDK")):
        low, high = (manifest[key][field] for field in ("min_version", "max_version"))
        if version(low) > version(high):
            raise ValueError(f"Reversed {key} compatibility range")
        if f"[![{label} {low}–{high}]" not in readme or f"-{low}--{high}-" not in readme:
            raise ValueError(f"README badge differs from {key} compatibility bounds")
    if manifest["manifest_version"] != 2 or manifest["id"] != "WhiteCloudOL.maimai-tts-plugin":
        raise ValueError("Unexpected plugin manifest schema or id")
    markers = {
        README: (f"[![Plugin {number}]", f"/releases/tag/v{number})"),
        WEBUI: (f"MAIMAI TTS / {number} <",),
        CHANGELOG: (f"## {number}",),
    }
    for path, strings in markers.items():
        for marker in strings:
            if marker not in path.read_text(encoding="utf-8"):
                raise ValueError(f"{path}: expected {marker}")
    headings = re.findall(r"^## (\d+\.\d+\.\d+)$", CHANGELOG.read_text(encoding="utf-8"), re.M)
    if not headings or headings[0] != number or len(headings) != len(set(headings)):
        raise ValueError("The changelog must start with the manifest version and contain unique version sections")

    ui = read_json(Path("webui.json"))
    if ui["schema_version"] != 2 or "custom_pages" not in ui["required_capabilities"]:
        raise ValueError("Expected a schema v2 custom WebUI")
    required = [
        "plugin.py",
        "LICENSE",
        "requirements.txt",
        manifest["changelog"],
        manifest["display"]["icon"]["value"],
        "assets/voice_presets.json",
        "assets/volcengine_seed3_voices.json",
        "assets/breeze_audio_tags.json",
    ]
    pages = ui["pages"]
    if not pages or len({page["id"] for page in pages}) != len(pages):
        raise ValueError("Expected unique WebUI pages")
    for page in pages:
        if page["mode"] == "custom":
            required.append(page["entry"])
    for value in required:
        path = Path(value)
        if path.is_absolute() or not path.resolve().is_relative_to(Path.cwd()) or not path.is_file():
            raise ValueError(f"Missing or unsafe package path: {value}")
    requirements = {
        dependency["name"] + dependency["version_spec"]
        for dependency in manifest["dependencies"]
        if dependency["type"] == "python_package"
    }
    if requirements != set(Path("requirements.txt").read_text(encoding="utf-8").splitlines()):
        raise ValueError("Manifest Python dependencies and requirements.txt differ")
    return manifest


def matrix(proposal: Dict[str, Any]) -> None:
    manifest = check()
    min_host, max_host = (manifest["host_application"][key] for key in ("min_version", "max_version"))
    min_sdk, max_sdk = (manifest["sdk"][key] for key in ("min_version", "max_version"))
    releases = host_releases()
    lowest = host_commit(releases[min_host])
    if proposal:
        highest, latest_sdk = proposal["host_commit"], proposal["sdk"]
        most_recent = proposal["host"]
    else:
        most_recent = max(
            (num for num in releases if version(min_host) <= version(num) <= version(max_host)), key=version
        )
        highest, latest_sdk = host_commit(releases[most_recent]), max_sdk
    hosts = [
        {"version": min_host, "commit": lowest, "sdk": min_sdk},
        {"version": most_recent, "commit": highest, "sdk": latest_sdk},
    ]
    if hosts[0] == hosts[1]:
        hosts.pop()
    emit(
        sdk=list(dict.fromkeys((min_sdk, max_sdk))),
        hosts={"include": hosts},
        browser_host=highest,
        browser_sdk=latest_sdk,
    )


def notes(manifest: Dict[str, Any], proposal: Dict[str, Any]) -> str:
    number, previous = manifest["version"], proposal["previous"]
    host, sdk = manifest["host_application"], manifest["sdk"]
    release_section = CHANGELOG.read_text(encoding="utf-8").split(f"\n## {number}\n", 1)[1].split("\n## ", 1)[0]
    entries = "\n".join(line for line in release_section.splitlines() if line.startswith("- "))
    if not entries:
        raise ValueError(f"No changelog entries for v{number}")
    return (
        f"# Features\n\n{entries}\n\n"
        "# Fixes\n\n"
        f"运行要求为 MaiBot **{host['min_version']}–{host['max_version']}**、"
        f"插件 SDK **{sdk['min_version']}–{sdk['max_version']}**。升级后重载插件并刷新 WebUI。\n\n"
        f"**Full Changelog**: [{previous}...v{number}](https://github.com/{PLUGIN_REPO}/compare/{previous}...v{number})\n"
    )


def publish(proposal: Dict[str, Any]) -> None:
    base = proposal["base"]
    if command("git", "rev-parse", "HEAD") != base:
        raise ValueError("Checkout differs from the tested main revision")
    if command("git", "ls-remote", "origin", "refs/heads/main").split()[0] != base:
        raise ValueError("main changed during CI; the next run will test the new revision")
    if stable_release(PLUGIN_REPO)["tag"] != proposal["previous"]:
        raise ValueError("The latest plugin release changed during CI")
    manifest = check()
    number = manifest["version"]
    if number != proposal["version"]:
        raise ValueError("Plugin version differs from the tested proposal")
    body = notes(manifest, proposal)
    tag = f"v{number}"
    tag_ref = f"refs/tags/{tag}"
    existing = command("git", "ls-remote", "origin", tag_ref).split()
    if proposal["resume"]:
        if existing != [base, tag_ref]:
            raise ValueError(f"{tag} is no longer at the tested main revision")
    else:
        if existing:
            raise ValueError(f"{tag} already exists")
        subprocess.run(["git", "add", "--", *map(str, PACKAGE_FILES)], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=github-actions[bot]",
                "-c",
                "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit",
                "-m",
                f"chore(release): prepare {tag} for upstream compatibility",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "push",
                "--atomic",
                "origin",
                "HEAD:refs/heads/main",
                f"HEAD:{tag_ref}",
            ],
            check=True,
        )
    target = command("git", "rev-parse", "HEAD")
    if command("git", "ls-remote", "origin", "refs/heads/main").split()[0] != target:
        raise ValueError("main moved before publishing the tested revision")
    if command("git", "ls-remote", "origin", tag_ref).split() != [target, tag_ref]:
        raise ValueError(f"{tag} moved before publishing the tested revision")
    if stable_release(PLUGIN_REPO)["tag"] != proposal["previous"]:
        raise ValueError("The latest plugin release changed before publishing")
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            PLUGIN_REPO,
            "--latest",
            "--verify-tag",
            "--title",
            f"{manifest['name']} {tag}",
            "--notes-file",
            "-",
        ],
        input=body,
        encoding="utf-8",
        check=True,
    )


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("operation", choices=("plan", "prepare", "matrix", "check", "publish"))
    operation = parser.parse_args().operation
    proposal = json.loads(os.environ.get("COMPATIBILITY_PROPOSAL", "{}"))
    if operation == "plan":
        plan()
    elif operation == "prepare":
        apply_proposal(proposal)
    elif operation == "matrix":
        apply_proposal(proposal)
        matrix(proposal)
    elif operation == "check":
        check()
    elif operation == "publish":
        apply_proposal(proposal)
        publish(proposal)


if __name__ == "__main__":
    main()
