"""Exercise release gates without a GitHub or PyPI account."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from urllib.error import HTTPError

import pytest
import yaml

from scripts import verify_release as release

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
REPO = "example/vault"
SHA = "a" * 40
HEAD = {"ref": "release/v2.1.0", "repo": {"full_name": REPO}}


def project(version):
    return {"project": {"name": release.PACKAGE, "version": version}}


@pytest.mark.parametrize("version", ["2.0.1", "2.1.0", "3.0.0"])
def test_release_bump(version):
    head = dict(HEAD, ref="release/v" + version)
    assert release.candidate(project("2.0.0"), project(version), {"uv.lock", "pyproject.toml"},
                             head, REPO) == "v" + version


@pytest.mark.parametrize("case", ["ordinary", "fork", "missing_repo", "stale", "mixed", "dependencies",
                                   "unchanged", "downgrade", "skipped", "invalid"])
def test_refuse_unreviewed_version_change(case):
    head = dict(HEAD)
    before = project("2.0.0")
    version = {"unchanged": "2.0.0", "downgrade": "1.9.0", "skipped": "2.2.0",
               "invalid": "2.1.0rc1"}.get(case, "2.1.0")
    after = project(version)
    files = {"uv.lock", "pyproject.toml"}
    head["ref"] = "release/v" + version
    if case == "ordinary":
        head["ref"] = "feat/other"
        assert not release.candidate(before, before, files, head, REPO)
    if case == "stale":
        head["ref"] = "release/v2.0.1"
    if case == "fork":
        head["repo"] = {"full_name": "other/vault"}
    if case == "missing_repo":
        head["repo"] = None
    if case == "mixed":
        files.add("src/other.py")
    if case == "dependencies":
        after["project"]["dependencies"] = ["unexpected"]
    with pytest.raises(SystemExit):
        release.candidate(before, after, files, head, REPO)


@pytest.mark.parametrize("case", ["merged", "direct", "open", "other_sha", "other_base", "ambiguous"])
def test_release_requires_exact_merged_pr(monkeypatch, case):
    pr = dict(head=HEAD, base=dict(ref="main", repo=HEAD["repo"]), merge_commit_sha=SHA, merged_at="today")
    if case == "open":
        pr["merged_at"] = None
    if case == "other_sha":
        pr["merge_commit_sha"] = "b" * 40
    if case == "other_base":
        pr["base"]["ref"] = "develop"
    pulls = {"direct": [], "ambiguous": [pr, pr]}.get(case, [pr])

    def api(cmd):
        assert cmd == ["gh", "api", f"repos/{REPO}/commits/{SHA}/pulls"]
        return json.dumps(pulls)

    monkeypatch.setattr(subprocess, "check_output", api)
    if case == "merged":
        assert release.release_head({}, REPO, SHA) == HEAD
    else:
        with pytest.raises(SystemExit):
            release.release_head({}, REPO, SHA)


def test_release_tags_before_ci_and_rechecks_before_upload():
    workflow = SCRIPTS.parent / ".github/workflows/publish.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    tag_step = jobs["tag"]["steps"][-1]
    assert tag_step["if"] == "steps.release.outputs.tag != ''"
    assert tag_step["run"] == 'bash scripts/release_tag.sh "$TAG" "$GITHUB_SHA"'
    assert jobs["ci"]["needs"] == "tag"
    assert jobs["preflight"]["needs"] == "ci"
    assert set(jobs["publish"]["needs"]) == {"ci", "preflight"}
    retry_guard = jobs["publish"]["steps"][-2]
    assert retry_guard["if"] == "needs.preflight.outputs.checked != github.run_attempt"
    assert "exit 1" in retry_guard["run"]
    assert set(jobs["release"]["needs"]) == {"ci", "publish"}
    assert 'release_tag.sh "$TAG" "$GITHUB_SHA" verify' in jobs["preflight"]["steps"][-1]["run"]


def test_distribution_retry_requires_identical_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("dist").mkdir()
    wheel = "some_vault_some_mcp-2.1.0-py3-none-any.whl"
    source = "some_vault_some_mcp-2.1.0.tar.gz"
    local = {}
    for name in (wheel, source):
        data = name.encode()
        (Path("dist") / name).write_bytes(data)
        local[name] = hashlib.sha256(data).hexdigest()
    remote = {}
    monkeypatch.setattr(release, "published", lambda version: remote)
    monkeypatch.setattr(release.time, "sleep", lambda delay: None)
    release.check_files("v2.1.0", complete=False)
    remote[wheel] = local[wheel]
    release.check_files("v2.1.0", complete=False)
    with pytest.raises(SystemExit, match="both tested files"):
        release.check_files("v2.1.0", complete=True)
    remote[source] = local[source]
    release.check_files("v2.1.0", complete=True)
    remote[wheel] = "different"
    with pytest.raises(SystemExit, match="do not match"):
        release.check_files("v2.1.0", complete=False)
    with pytest.raises(SystemExit, match="exactly"):
        release.check_files("v2.1.1", complete=False)


@pytest.mark.parametrize("code", [404, 503])
def test_pypi_only_treats_404_as_absent(monkeypatch, code):
    def fail(url, timeout):
        raise HTTPError(url, code, "error", {}, None)

    monkeypatch.setattr(release, "urlopen", fail)
    if code == 404:
        assert not release.published("2.1.0")
    else:
        with pytest.raises(HTTPError):
            release.published("2.1.0")


@pytest.fixture
def repository(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Bash release tooling")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Release test")
    git("config", "user.email", "test@example.org")
    git("init", "--bare", str(tmp_path / "origin"))
    git("remote", "add", "origin", str(tmp_path / "origin"))
    Path("scripts").mkdir()
    shutil.copy(SCRIPTS / "release.sh", "scripts")
    Path("pyproject.toml").write_text('[project]\nname = "some-vault-some-mcp"\nversion = "2.0.0"\n')
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))
    subprocess.run(["uv", "lock"], check=True)
    git("add", ".")
    git("commit", "-m", "main")
    git("push", "-u", "origin", "main")
    return git


@pytest.fixture
def release_cli(repository, tmp_path, monkeypatch):
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
echo "$1" >> ../gh-calls
case "$1" in
  auth) exit 0 ;;
  repo) echo example/vault ;;
  api) echo 'Merged #42' ;;
  pr) echo "$@" > ../pr ;;
  *) exit 1 ;;
esac
""")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return repository


@pytest.mark.parametrize("answer", ["n\n", "\n", "maybe\n", ""])
def test_cancel_major_bump_before_any_changes(release_cli, tmp_path, answer):
    git = release_cli
    refs = git("show-ref")
    result = subprocess.run(["bash", "scripts/release.sh", "major"], input=answer,
                            text=True, capture_output=True)
    assert result.returncode != 0
    assert "major" in result.stderr and "v2.0.0 -> v3.0.0" in result.stderr
    assert "release/v3.0.0" in result.stderr and "[y/N]" in result.stderr
    assert "before tests" in result.stderr
    assert "Cancelled" in result.stderr
    assert git("show-ref") == refs and git("status", "--porcelain") == ""
    assert not git("ls-remote", "origin", "refs/heads/release/*")
    assert not (tmp_path / "gh-calls").exists()


def test_version_changed_on_pull_requires_new_confirmation(release_cli, tmp_path):
    git = release_cli
    git("switch", "-c", "upstream")
    subprocess.run(["uv", "version", "2.1.0", "--no-sync"], check=True)
    git("commit", "-am", "another release")
    git("push", "origin", "HEAD:main")
    git("switch", "main")

    result = subprocess.run(["bash", "scripts/release.sh", "patch"], input="y\n",
                            text=True, capture_output=True)
    assert result.returncode != 0
    assert "v2.0.0 -> v2.0.1" in result.stderr and "version on main changed" in result.stderr
    assert git("rev-parse", "main") == git("rev-parse", "upstream")
    assert not git("branch", "--list", "release/*")
    assert (tmp_path / "gh-calls").read_text() == "auth\n"


def test_feature_pr_and_merge_schedule(repository, tmp_path, monkeypatch, capsys):
    git = repository
    base = git("rev-parse", "main")
    with Path("pyproject.toml").open("a") as project_file:
        project_file.write('description = "Updated description"\n')
    git("commit", "-am", "Update project metadata")
    event = tmp_path / "event"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_SHA", git("rev-parse", "HEAD"))
    event.write_text(json.dumps({"pull_request": {"base": {"sha": base}, "head": {"ref": "feature"}}}))
    release.check()
    assert capsys.readouterr().out == "suite=full\n"
    event.write_text(json.dumps({"before": base}))
    release.check()
    assert capsys.readouterr().out == "suite=skip\n"


def test_release_pr_and_merge_gate(release_cli, tmp_path, monkeypatch, capsys):
    git = release_cli
    base = git("rev-parse", "main")
    subprocess.run(["bash", "scripts/release.sh", "minor"], input="yes\n", text=True, check=True)
    assert git("branch", "--show-current") == "main"
    assert git("rev-parse", "origin/main") == base
    assert git("tag") == ""
    preview = (tmp_path / "pr").read_text()
    assert "--base main --head release/v2.1.0" in preview and "Merged #42" in preview
    assert "creates v2.1.0 before tests" in preview
    git("merge", "--no-ff", "origin/release/v2.1.0", "-m", "merge release")
    sha = git("rev-parse", "HEAD")
    event = tmp_path / "event"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": base}, "head": HEAD}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_SHA", sha)
    monkeypatch.setattr(release, "published", lambda version: {"wheel": "exists"})
    with pytest.raises(SystemExit, match="already exists"):
        release.check()
    lock = Path("uv.lock")
    original = lock.read_text()
    lock.write_text(original + '\n[[package]]\nname = "other"\nversion = "1.0"\n')
    with pytest.raises(SystemExit, match="locked dependencies"):
        release.check()
    lock.write_text(original)
    monkeypatch.setattr(release, "published", lambda version: {})
    release.check()
    assert capsys.readouterr().out == "suite=build\n"
    event.write_text(json.dumps({"before": base}))
    monkeypatch.setattr(release, "release_head", lambda *args: HEAD)
    release.check()
    assert capsys.readouterr().out == "suite=full\ntag=v2.1.0\nprevious=v2.0.0\n"


@pytest.mark.parametrize("mode", ["new", "local", "annotated", "both", "wrong", "wrong_local", "missing"])
def test_tag_exact_commit_after_main_advances(repository, mode):
    git = repository
    sha = git("rev-parse", "main")
    git("commit", "--allow-empty", "-m", "later")
    git("push", "origin", "main")
    if mode in {"annotated", "both", "wrong"}:
        git("tag", "-m", "existing", "v2.1.0", "HEAD" if mode == "wrong" else sha)
        git("push", "origin", "refs/tags/v2.1.0")
        git("tag", "-d", "v2.1.0")
    if mode in {"both", "local", "wrong_local"}:
        git("tag", "v2.1.0", "HEAD" if mode == "wrong_local" else sha)
    ref = "refs/tags/v2.1.0"
    remote = git("ls-remote", "origin", ref)
    cmd = ["bash", str(SCRIPTS / "release_tag.sh"), "v2.1.0", sha]
    if mode == "missing":
        cmd.append("verify")
    result = subprocess.run(cmd)
    if mode in {"wrong", "wrong_local", "missing"}:
        assert result.returncode != 0
    else:
        assert result.returncode == 0
        subprocess.run(cmd + ["verify"], check=True)
        assert git("rev-parse", "FETCH_HEAD^{commit}") == sha
    if mode not in {"new", "local"}:
        assert git("ls-remote", "origin", ref) == remote
