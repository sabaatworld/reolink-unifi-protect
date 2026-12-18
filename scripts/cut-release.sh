#!/usr/bin/env bash
# Cut a release: bump the version, rename the changelog section,
# commit both, tag, and optionally push. See RELEASING.md for the
# full process and the patch/minor/major classification rules.
#
# Usage:
#   cut-release.sh <patch|minor|major> [--dry-run] [--push]
#                  [--skip-tests] [--confirm-major]
#
# Environment:
#   PYTHON_BIN    python for tests/extractor (default: python3)
#   RELEASE_DATE  changelog date override (default: today)
set -euo pipefail

BUMP="${1:-}"
case "$BUMP" in
    patch|minor|major) shift ;;
    *) echo "usage: cut-release.sh <patch|minor|major> [--dry-run] [--push] [--skip-tests] [--confirm-major]" >&2; exit 2 ;;
esac

DRY_RUN=0 PUSH=0 SKIP_TESTS=0 CONFIRM_MAJOR=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --push) PUSH=1 ;;
        --skip-tests) SKIP_TESTS=1 ;;
        --confirm-major) CONFIRM_MAJOR=1 ;;
        *) echo "unknown flag: $arg" >&2; exit 2 ;;
    esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
RELEASE_DATE="${RELEASE_DATE:-$(date +%F)}"

[ "$(git branch --show-current)" = "main" ] \
    || fail "not on branch main (detached HEAD or wrong branch); switch to main first"

[ -z "$(git status --porcelain)" ] \
    || fail "working tree is not clean; commit or stash changes first"

if [ "$BUMP" = "major" ] && [ "$CONFIRM_MAJOR" = "0" ]; then
    fail "major releases need the owner's go-ahead: pass --confirm-major only after the owner approves"
fi

git fetch --tags origin >/dev/null 2>&1 \
    || fail "git fetch --tags origin failed; an up-to-date origin/main is required"

git rev-parse --verify origin/main >/dev/null 2>&1 \
    || fail "origin/main not found after fetch"

git merge-base --is-ancestor origin/main HEAD \
    || fail "origin/main is not an ancestor of HEAD (behind or diverged); rebase/fast-forward onto origin/main first"

# Highest strict-semver tag (v1.2.3 only; v1.2.3-rc1 etc. never qualify).
ALL_TAGS="$(git tag --list 'v*.*.*')"
STRICT_TAGS="$(printf '%s\n' "$ALL_TAGS" | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true)"
BASE_TAG=""
if [ -n "$STRICT_TAGS" ]; then
    BASE_TAG="$(printf '%s\n' "$STRICT_TAGS" | sort -V | tail -n 1)"
fi

if [ -n "$BASE_TAG" ]; then
    git merge-base --is-ancestor "$BASE_TAG" HEAD \
        || fail "latest tag $BASE_TAG is not an ancestor of HEAD; refusing to compute a version from it"
    BASE_VERSION="${BASE_TAG#v}"
else
    BASE_VERSION="0.0.0"
fi

IFS=. read -r BASE_MAJOR BASE_MINOR BASE_PATCH <<< "$BASE_VERSION"
case "$BUMP" in
    patch) NEXT_VERSION="$BASE_MAJOR.$BASE_MINOR.$((BASE_PATCH + 1))" ;;
    minor) NEXT_VERSION="$BASE_MAJOR.$((BASE_MINOR + 1)).0" ;;
    major) NEXT_VERSION="$((BASE_MAJOR + 1)).0.0" ;;
esac

if [ -z "$BASE_TAG" ]; then
    [ "$BUMP" = "major" ] \
        || fail "no prior release tag exists; the first release must be a major (1.0.0)"
    NEXT_VERSION="1.0.0"
fi

NEXT_TAG="v$NEXT_VERSION"
if git rev-parse -q --verify "refs/tags/$NEXT_TAG" >/dev/null; then
    fail "tag $NEXT_TAG already exists locally; refusing"
fi
if [ -n "$(git ls-remote --tags origin "refs/tags/$NEXT_TAG" 2>/dev/null)" ]; then
    fail "tag $NEXT_TAG already exists on origin; refusing"
fi

# Changelog gate runs in every mode (including --dry-run): the
# [Unreleased] section must exist, the computed version must not
# already have a section, and there must be at least one real entry.
NEXT_VERSION="$NEXT_VERSION" "$PYTHON_BIN" - <<'PY'
import os
import re
import sys
from pathlib import Path

keys = [
    m.group("key")
    for line in Path("CHANGELOG.md").read_text().splitlines()
    if (m := re.match(r"^## \[(?P<key>[^\]]+)\]", line))
]
if "Unreleased" not in keys:
    sys.exit("ERROR: CHANGELOG.md has no [Unreleased] section")
if os.environ["NEXT_VERSION"] in keys:
    sys.exit(f"ERROR: CHANGELOG.md already has a [{os.environ['NEXT_VERSION']}] section")

text = Path("CHANGELOG.md").read_text()
body = text.split("## [Unreleased]", 1)[1]
body = re.split(r"^## \[", body, flags=re.M)[0]
body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
real = [
    ln for ln in body.splitlines()
    if ln.strip() and not ln.strip().startswith("###") and ln.strip() != "- _Nothing yet._"
]
if not real:
    sys.exit(
        "ERROR: [Unreleased] has no changelog entries "
        "(only blanks, comments, headings or the placeholder)"
    )
PY

# Summary in all modes, before any mutation: what is being released.
echo "NEXT_VERSION=$NEXT_VERSION"
echo "TAG=$NEXT_TAG"
echo "--- since ${BASE_TAG:-the beginning} ---"
if [ -n "$BASE_TAG" ]; then
    git log --oneline "$BASE_TAG..HEAD"
else
    git log --oneline HEAD
fi
echo "--- end summary ---"

if [ "$DRY_RUN" = "1" ]; then
    echo "dry-run: no changes made"
    exit 0
fi

# Run the suite BEFORE mutating anything: a failing gate leaves a
# clean tree and a rerunnable script, never a half-renamed changelog.
if [ "$SKIP_TESTS" = "0" ]; then
    "$PYTHON_BIN" -m pytest -q
fi

# Validate + rewrite CHANGELOG.md and version.py in one python pass
# (portable on macOS BSD and GNU userlands alike; never sed -i).
NEXT_VERSION="$NEXT_VERSION" RELEASE_DATE="$RELEASE_DATE" "$PYTHON_BIN" - <<'PY'
import os
import re
import sys
from pathlib import Path

next_version = os.environ["NEXT_VERSION"]
release_date = os.environ["RELEASE_DATE"]
placeholder = "- _Nothing yet._"
heading_re = re.compile(r"^## \[(?P<key>[^\]]+)\]")

path = Path("CHANGELOG.md")
lines = path.read_text().splitlines()

# Locate sections.
sections = []  # (key, heading_index)
for i, line in enumerate(lines):
    m = heading_re.match(line)
    if m:
        sections.append((m.group("key"), i))
keys = [k for k, _ in sections]
if "Unreleased" not in keys:
    sys.exit("ERROR: CHANGELOG.md has no [Unreleased] section")
if next_version in keys:
    sys.exit(f"ERROR: CHANGELOG.md already has a [{next_version}] section")

u_idx = keys.index("Unreleased")
u_start = sections[u_idx][1]
u_end = sections[u_idx + 1][1] if u_idx + 1 < len(sections) else len(lines)
old_body = lines[u_start + 1:u_end]

# Strip HTML comments, then require a real entry line.
no_comments = re.sub(r"<!--.*?-->", "", "\n".join(old_body), flags=re.S).splitlines()
real = [
    ln for ln in no_comments
    if ln.strip() and not ln.strip().startswith("###") and ln.strip() != placeholder
]
if not real:
    sys.exit(
        "ERROR: [Unreleased] has no changelog entries "
        "(only blanks, comments, headings or the placeholder)"
    )

kept = [
    ln for ln in no_comments
    if ln.strip() != placeholder
]
while kept and not kept[0].strip():
    kept.pop(0)
while kept and not kept[-1].strip():
    kept.pop()

new_lines = lines[:u_start]
new_lines.append("## [Unreleased]")
new_lines.append("")
new_lines.append(placeholder)
new_lines.append("")
new_lines.append(f"## [{next_version}] - {release_date}")
new_lines.append("")
new_lines.extend(kept)
new_lines.extend(lines[u_end:])
path.write_text("\n".join(new_lines) + "\n")

Path("unifi/version.py").write_text(
    "# Generated by scripts/cut-release.sh — do not edit by hand.\n"
    f'__version__ = "{next_version}"\n'
)
PY

git add CHANGELOG.md unifi/version.py
git commit -q --only CHANGELOG.md unifi/version.py -m "chore(release): $NEXT_TAG"
git tag "$NEXT_TAG"
echo "release commit + tag $NEXT_TAG created locally"

if [ "$PUSH" = "1" ]; then
    echo "pushing main and $NEXT_TAG (if a push fails, push only the missing ref; never rerun this script, never move the tag)"
    git push origin main
    git push origin "$NEXT_TAG"
    echo "pushed $NEXT_TAG"
fi
