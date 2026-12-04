#!/usr/bin/env bash
# Fail when a release adds migrations but is only a patch bump.
# Policy (owner, 2026-12-04): a release that adds migration files since the previous release tag
# must be at least a minor bump. Major and minor bumps always pass.
#
# Usage: scripts/check_release_bump.sh <new_version> [base_rev] [head_rev]
#   new_version  X.Y.Z of the release (from the release/vX.Y.Z branch name)
#   base_rev     revision the release merges into; the previous tag is the highest vX.Y.Z tag
#                that is an ancestor of it (default: origin/main)
#   head_rev     revision that holds the release (default: HEAD)
# Needs full history and tags (fetch-depth 0). Uses only git and bash.
set -euo pipefail

NEW_VERSION="${1:?usage: $0 <new_version> [base_rev] [head_rev]}"
BASE_REV="${2:-origin/main}"
HEAD_REV="${3:-HEAD}"

if [[ ! "$NEW_VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
  echo "::error::Version '$NEW_VERSION' is not a canonical X.Y.Z (no leading zeros)"; exit 1
fi
NEW_MAJOR="${BASH_REMATCH[1]}"; NEW_MINOR="${BASH_REMATCH[2]}"

PREV_TAG="$(git tag --merged "$BASE_REV" --list 'v[0-9]*.[0-9]*.[0-9]*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n1 || true)"
if [ -z "$PREV_TAG" ]; then
  echo "No previous release tag reachable from $BASE_REV; nothing to compare."; exit 0
fi

[[ "$PREV_TAG" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]
PREV_MAJOR="${BASH_REMATCH[1]}"; PREV_MINOR="${BASH_REMATCH[2]}"

if [ "$(printf '%s\n' "${PREV_TAG#v}" "$NEW_VERSION" | sort -V | tail -n1)" != "$NEW_VERSION" ] || [ "${PREV_TAG#v}" = "$NEW_VERSION" ]; then
  echo "::error::v$NEW_VERSION is not higher than the latest tag $PREV_TAG."; exit 1
fi

if [ "$NEW_MAJOR" != "$PREV_MAJOR" ] || [ "$NEW_MINOR" != "$PREV_MINOR" ]; then
  echo "v$NEW_VERSION is a major or minor bump over $PREV_TAG: OK."; exit 0
fi

ADDED="$(git diff --no-renames --diff-filter=A --name-only "$PREV_TAG" "$HEAD_REV" -- 'src/*/migrations/[0-9]*.py')"
if [ -n "$ADDED" ]; then
  echo "::error::v$NEW_VERSION is a patch bump over $PREV_TAG, but the release adds migrations. Use at least a minor bump."
  echo "Added migration files since $PREV_TAG:"
  echo "$ADDED" | sed 's/^/  - /'
  exit 1
fi
echo "v$NEW_VERSION is a patch bump over $PREV_TAG and adds no migrations: OK."
