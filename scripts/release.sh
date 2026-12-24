#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || ! "$1" =~ ^(major|minor|patch)$ ]]; then
    echo "Usage: $0 <major|minor|patch>" >&2
    exit 1
fi
cd "$(dirname "$0")/.."
require_clean_main() {
    if [[ "$(git branch --show-current)" != main || -n "$(git status --porcelain)" ]]; then
        echo "Start on a clean main branch." >&2
        exit 1
    fi
}
require_clean_main

previous="v$(uv version --short)"
version="$(uv version --bump "$1" --dry-run --no-sync --short)"
tag="v$version"
branch="release/$tag"
cat >&2 <<EOF
$previous -> $tag ($1 bump)

This will update main from origin and create $branch.
It will commit pyproject.toml and uv.lock, push the branch and open a PR against main.
Merging that PR tags the verified merge before tests. Publication requires passing CI.
EOF
printf 'Open the release PR for %s? [y/N] ' "$tag" >&2
if ! read -r answer || [[ ! "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]; then
    echo "Cancelled." >&2
    exit 1
fi

require_clean_main
gh auth status >/dev/null
git pull --ff-only origin main
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
    echo "Local main has unpublished commits." >&2
    exit 1
fi

if [[ "v$(uv version --short)" != "$previous" ]]; then
    echo "The version on main changed. Run the command again to review the new bump." >&2
    exit 1
fi
repo="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
notes="$(gh api "repos/$repo/releases/generate-notes" -f tag_name="$tag" \
    -f previous_tag_name="$previous" -f target_commitish="$(git rev-parse HEAD)" --jq .body)"

git switch -c "$branch"
uv version "$version" --no-sync
git add pyproject.toml uv.lock
git commit -m "Release $tag"
git push -u origin "$branch"
git switch main
gh pr create --repo "$repo" --base main --head "$branch" --title "Release $tag" \
    --body "Merging this PR creates $tag before tests. PyPI and GitHub publication require passing CI.

## Release notes preview

$notes"
