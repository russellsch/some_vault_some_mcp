"""Recognize release PRs and verify the exact distributions published to PyPI."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib
from urllib.error import HTTPError
from urllib.request import urlopen

PACKAGE = "some-vault-some-mcp"


def candidate(before, after, changed, head, repo):
    old, new = before["project"]["version"], after["project"]["version"]
    if old == new:
        if head["ref"].startswith("release/"):
            raise SystemExit("Release PR must bump the version")
        return ""
    if head["ref"] != f"release/v{new}" or (head.get("repo") or {}).get("full_name") != repo:
        raise SystemExit("Only a release branch in this repository can change the version")
    if changed != {"pyproject.toml", "uv.lock"} or after["project"]["name"] != PACKAGE:
        raise SystemExit("Release PR must change only the package version and lockfile")
    expected = before | {"project": before["project"] | {"version": new}}
    if expected != after:
        raise SystemExit("Release PR includes unrelated project changes")
    major, minor, patch = map(int, old.split("."))
    if new not in {f"{major+1}.0.0", f"{major}.{minor+1}.0", f"{major}.{minor}.{patch+1}"}:
        raise SystemExit("Expected a major, minor or patch bump")
    return "v" + new


def release_head(event, repo, sha):
    if "pull_request" in event:
        return event["pull_request"]["head"]
    pulls = json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/commits/{sha}/pulls"]))
    merged = [pr for pr in pulls if pr["merged_at"] and pr["base"]["ref"] == "main"
              and pr["base"]["repo"]["full_name"] == repo and pr["merge_commit_sha"] == sha]
    if len(merged) != 1:
        raise SystemExit("Version change must be the merge of one release PR into main")
    return merged[0]["head"]


def check_lock(base, version):
    expected = tomllib.loads(subprocess.check_output(["git", "show", f"{base}:uv.lock"], text=True))
    project, = [pkg for pkg in expected["package"] if pkg["name"] == PACKAGE]
    project["version"] = version
    if tomllib.loads(Path("uv.lock").read_text()) != expected:
        raise SystemExit("Release PR must not change locked dependencies")


def check():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    base = event["pull_request"]["base"]["sha"] if "pull_request" in event else event["before"]
    before = tomllib.loads(subprocess.check_output(["git", "show", f"{base}:pyproject.toml"], text=True))
    after = tomllib.loads(Path("pyproject.toml").read_text())
    version = after["project"]["version"]
    if before["project"]["version"] == version and "pull_request" not in event:
        print("suite=skip")
        return
    head = release_head(event, repo, sha)
    changed = set(subprocess.check_output(["git", "diff", "--name-only", base, sha], text=True).splitlines())
    tag = candidate(before, after, changed, head, repo)
    if not tag:
        print("suite=full")
        return
    check_lock(base, version)
    if "pull_request" in event:
        if published(version):
            raise SystemExit(f"{tag} already exists on PyPI")
        print("suite=build")
        return
    print("suite=full")
    print(f"tag={tag}")
    print("previous=v" + before["project"]["version"])


def published(version):
    try:
        with urlopen(f"https://pypi.org/pypi/{PACKAGE}/{version}/json", timeout=30) as response:
            return {f["filename"]: f["digests"]["sha256"] for f in json.load(response)["urls"]}
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return {}


def check_files(tag, *, complete):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise SystemExit("Invalid release tag")
    version = tag[1:]
    stem = f"some_vault_some_mcp-{version}"
    expected = {stem + ".tar.gz", stem + "-py3-none-any.whl"}
    local = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
             for p in Path("dist").iterdir() if p.name != ".gitignore"}
    if local.keys() != expected:
        raise SystemExit("Expected exactly the release wheel and source archive")
    # PyPI's JSON index can lag the final file upload.
    for delay in (0, 5, 15, 30):
        time.sleep(delay)
        remote = published(version)
        if not remote.items() <= local.items():
            raise SystemExit("PyPI files do not match the tested build")
        if not complete or remote == local:
            return
    raise SystemExit("PyPI does not yet serve both tested files. Retry this job.")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        check()
    elif len(sys.argv) == 3 and sys.argv[2] in {"partial", "complete"}:
        check_files(sys.argv[1], complete=sys.argv[2] == "complete")
    else:
        raise SystemExit("Usage: verify_release.py [TAG partial|complete]")
