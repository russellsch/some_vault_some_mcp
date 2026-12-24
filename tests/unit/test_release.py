import os
from pathlib import Path
import shutil
import subprocess

import pytest

from scripts import verify_release


@pytest.mark.parametrize("case", ["ok", "stale", "absent", "missing", "skipped", "cancelled", "failure",
                                   "older", "wrong_tag", "earlier_attempt"])
def test_release_requires_matching_native_ci(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    version = "1.2.0" if case == "older" else "2.0.0"
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{version}"')
    sha = "a" * 40
    run = dict(head_sha=sha, conclusion="success", id=11, run_attempt=2)
    jobs = [dict(name="required", conclusion=case if case in {"skipped", "cancelled", "failure"} else "success")]

    def api(endpoint):
        if endpoint == "commits/main":
            return {"sha": "b" * 40 if case == "stale" else sha}
        if endpoint.startswith("actions/workflows/ci.yml/runs?"):
            return {"workflow_runs": [] if case == "absent" else [run]}
        assert endpoint == "actions/runs/11/attempts/2/jobs"
        return {"jobs": [] if case in {"missing", "earlier_attempt"} else jobs}

    monkeypatch.setattr(verify_release, "api", api)
    if case == "ok":
        verify_release.verify(sha, "v2.0.0")
    else:
        with pytest.raises(SystemExit):
            verify_release.verify(sha, "v9.0.0" if case == "wrong_tag" else "v" + version)


@pytest.mark.skipif(os.name == "nt", reason="Bash release script")
@pytest.mark.parametrize("tag", ["new", "local", "remote", "both", "wrong", "wrong_local"])
def test_publish_reuses_only_tags_on_reviewed_commit(tmp_path, monkeypatch, tag):
    script = Path(__file__).resolve().parents[2] / "scripts/release.sh"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Release test")
    git("config", "user.email", "test@example.org")
    git("init", "--bare", str(tmp_path / "origin"))
    git("remote", "add", "origin", str(tmp_path / "origin"))
    Path("scripts").mkdir()
    shutil.copy(script, "scripts/release.sh")
    git("add", "scripts")
    git("commit", "-m", "previous")
    git("commit", "--allow-empty", "-m", "release")
    git("push", "origin", "main")
    sha = git("rev-parse", "HEAD")
    if tag != "new":
        git("tag", "-m", "existing", "v2.1.0", "HEAD^" if tag.startswith("wrong") else sha)
        existing = git("rev-parse", "refs/tags/v2.1.0")
        if tag in {"remote", "both", "wrong"}:
            git("push", "origin", "refs/tags/v2.1.0")
            git("tag", "-d", "v2.1.0")
            if tag == "both":
                git("tag", "v2.1.0", sha)

    # Keep Git real and isolate the version lookup, CI and release API.
    for name, body in (("uv", 'if [ "$4" = -c ]; then echo v2.1.0; fi'),
                       ("gh", 'if [ "$1" = release ]; then echo "$3" > ../published; fi')):
        command = tmp_path / name
        command.write_text("#!/bin/sh\n" + body + "\n")
        command.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(["bash", "scripts/release.sh", "publish", sha])
    remote = git("ls-remote", "origin", "refs/tags/v2.1.0")
    if tag == "wrong_local":
        assert not remote
    else:
        assert remote.split()[0] == (sha if tag == "new" else existing)
    published = tmp_path / "published"
    if tag.startswith("wrong"):
        assert result.returncode != 0 and not published.exists()
    else:
        assert result.returncode == 0 and published.read_text().strip() == "v2.1.0"
