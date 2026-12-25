# Releasing

**Merging a release PR into `main` approves publication.** Keep feature PRs unbumped. Finish one release before preparing the next.

## Routine release

1. Start on a clean `main` with Git, Bash, a recent `uv` and an authenticated GitHub CLI (`gh auth login`). Run **one** command.

   | Change | Command | Example from 2.1.0 |
   | --- | --- | --- |
   | Bug fix | `./scripts/release.sh patch` | 2.1.1 |
   | Compatible feature | `./scripts/release.sh minor` | 2.2.0 |
   | Breaking change | `./scripts/release.sh major` | 3.0.0 |

2. Check the bump type and both version numbers. Enter `y` or `yes` to proceed. Press Enter to cancel before any Git changes. If pulling `main` changes the version, the script stops so you can run it again and review the new bump.
3. Review the generated `release/vX.Y.Z` PR. Check the version, `uv.lock`, release notes preview and [qualification evidence](#qualification). The script returns to `main`. It leaves tagging and publication to GitHub Actions.
4. Wait for the PR checks. Merge the release PR when ready to publish. Keep the branch name and limit the diff to `pyproject.toml` and `uv.lock`.
5. Follow [Main CI and release](https://github.com/russellsch/some_vault_some_mcp/actions/workflows/publish.yml) for that merge. Verify the [PyPI files](https://pypi.org/project/some-vault-some-mcp/#files) and [GitHub release](https://github.com/russellsch/some_vault_some_mcp/releases).

## When CI runs

| Change | Checks |
| --- | --- |
| Feature PR | Run the full cross-platform matrix and test the latest allowed LanceDB version. |
| Ordinary merge to `main` | Skip CI. Changes to `pyproject.toml` still trigger a version check. |
| Release PR | Validate the version bump, PyPI availability and lockfile, then build both distributions. |
| Release merge to `main` | Verify and tag the release merge, then build distributions. Run the full suite on Ubuntu with Python 3.13, including Docker tests. |

Only a matching release PR in this repository can change the version. GitHub Actions verifies the merge and lockfile, then tags that exact commit before building. Wait for the `tag` job to finish before merging workflow changes. GitHub can reject the tag if the workflow files on `main` change first.

**A tag can exist without a published release.** Check PyPI and GitHub Releases to confirm publication.

On the release merge, CI builds a source archive and wheel once and tests the installed wheel on Ubuntu. After tests pass, `preflight` verifies the remote tag and checks the distributions against any files already on PyPI. A separate job publishes the tested files via PyPI Trusted Publishing. The last job verifies both PyPI hashes and publishes the GitHub release. GitHub generates final notes from merged PRs since the previous tag. If that tag was never published, include its missing changes when reviewing the release notes.

## Recovery

- If PR creation fails after pushing the branch, open the PR from that branch. Do not bump again.
- If tagging, the build or tests fail, inspect the failure and use **Re-run failed jobs** on the original run for transient errors. Leave the tag in place if tests fail. If a code fix is needed, merge it and release a new version.
- If GitHub rejects tag creation after a workflow change, verify the original release merge SHA and version. Push the missing tag at that exact SHA and retry the `tag` job. Never move a conflicting tag.
- For a preflight or PyPI upload failure, **re-run the `preflight` job** on the original run. Its dependent jobs run again using the tested distributions. This rechecks the tag and any existing PyPI files even after a partial upload. Retrying only `publish` stops before uploading.
- If both files are present and only the GitHub release failed, retry the `release` job.
- Stop on mismatched digests or missing original artifacts after a partial upload. Never replace published files. If the package needs a correction, prepare a new version.

## Qualification

Review installed-package results on Linux, Windows x64 NTFS and Apple Silicon with both APFS modes. Record the runner, filesystem, revision, skips, crash recovery and restore checks. Verify index and wildcard-search latency and memory on the target laptop.

Qualify each sync provider separately with a disposable local tree, paused sync, interrupted writes, retained evidence and a clean second peer. Keep unverified providers outside the support claim.

## One-time setup

Create the [GitHub environment](https://github.com/russellsch/some_vault_some_mcp/settings/environments) named `pypi`. Allow deployments from `main`. Configure the [PyPI Trusted Publisher](https://pypi.org/manage/project/some-vault-some-mcp/settings/publishing/) for owner `russellsch`, repository `some_vault_some_mcp`, workflow `publish.yml` and environment `pypi`.

The tag and GitHub release jobs need permission to write repository contents. Only the PyPI upload job receives `id-token: write`.
