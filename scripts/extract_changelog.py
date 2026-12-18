#!/usr/bin/env python3
"""Print one version's CHANGELOG.md section body to stdout.

Usage:
    extract_changelog.py <X.Y.Z>     section under `## [<X.Y.Z>]`
    extract_changelog.py --unreleased

The heading is excluded; the body ends at the next `## [` heading.
HTML comments and the `_Nothing yet._` placeholder are stripped.
Exits 1 when the section is missing or has no real content.
"""

import re
import sys
from pathlib import Path

PLACEHOLDER = "- _Nothing yet._"
HEADING = re.compile(r"^## \[(?P<key>[^\]]+)\]")


def section_body(text: str, key: str) -> str:
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        m = HEADING.match(line)
        if m and m.group("key") == key:
            start = i + 1
            break
    if start is None:
        raise SystemExit(f"changelog section [{key}] not found")
    body = []
    for line in lines[start:]:
        if HEADING.match(line):
            break
        body.append(line)
    # Strip HTML comments (guidance text must never ship in notes).
    joined = re.sub(r"<!--.*?-->", "", "\n".join(body), flags=re.S)
    kept = [ln for ln in joined.splitlines() if ln.strip() != PLACEHOLDER]
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    real = [ln for ln in kept if ln.strip() and not ln.strip().startswith("###")]
    if not real:
        raise SystemExit(f"changelog section [{key}] is empty")
    return "\n".join(kept)


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    key = "Unreleased" if argv[1] == "--unreleased" else argv[1]
    text = Path("CHANGELOG.md").read_text()
    print(section_body(text, key))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
