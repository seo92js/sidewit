#!/usr/bin/env bash
# Verifies a release tag before anything is published:
#   bash scripts/check-release.sh v0.1.0
# The tag must match backend/pyproject.toml, frontend/package.json and a dated CHANGELOG
# heading, and the tagged commit must be on main.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${1:?usage: check-release.sh vX.Y.Z}"
fail() { echo "release check failed: $*" >&2; exit 1; }

[[ "$TAG" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]] || fail "tag '$TAG' is not vMAJOR.MINOR.PATCH"
VERSION="${BASH_REMATCH[1]}"

backend="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$ROOT_DIR/backend/pyproject.toml" | head -1)"
[[ "$backend" == "$VERSION" ]] || fail "backend/pyproject.toml is $backend, tag is $VERSION"
frontend="$(sed -n 's/^  "version": "\(.*\)",$/\1/p' "$ROOT_DIR/frontend/package.json" | head -1)"
[[ "$frontend" == "$VERSION" ]] || fail "frontend/package.json is $frontend, tag is $VERSION"
grep -Eq "^## ${VERSION//./\\.} — [0-9]{4}-[0-9]{2}-[0-9]{2}$" "$ROOT_DIR/CHANGELOG.md" ||
  fail "CHANGELOG.md has no dated '## $VERSION — YYYY-MM-DD' heading"
# The release notes are this section; it must not be empty.
notes="$(awk -v heading="## $VERSION " '
  index($0, heading) == 1 { found = 1; next }
  found && /^## / { exit }
  found && NF { print }
' "$ROOT_DIR/CHANGELOG.md")"
[[ -n "$notes" ]] || fail "the CHANGELOG section for $VERSION is empty"

if [[ "${SKIP_MAIN_CHECK:-}" != 1 ]]; then
  git -C "$ROOT_DIR" fetch -q origin main
  git -C "$ROOT_DIR" merge-base --is-ancestor HEAD origin/main ||
    fail "the tagged commit is not on main"
fi

echo "release $VERSION verified"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then echo "version=$VERSION" >>"$GITHUB_OUTPUT"; fi
