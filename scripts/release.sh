#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || ! "$1" =~ ^(major|minor|patch)$ ]]; then
    echo "Usage: $0 <major|minor|patch>" >&2
    exit 1
fi
cd "$(dirname "$0")/.."
gh auth status >/dev/null
if [[ "$(git branch --show-current)" != main || -n "$(git status --porcelain)" ]]; then
    echo "Start on a clean main branch." >&2
    exit 1
fi
git pull --ff-only origin main
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
    echo "Local main has unpublished commits." >&2
    exit 1
fi

previous="v$(uv version --short)"
version="$(uv version --bump "$1" --dry-run --no-sync --short)"
tag="v$version"
branch="release/$tag"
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
    --body "Merging this PR approves publication of $tag after main CI passes.

## Release notes preview

$notes"
