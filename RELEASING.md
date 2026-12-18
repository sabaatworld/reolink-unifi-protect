# Releasing

How tagged releases of this bridge are made — by the owner, an agent,
or a contributor, always the same way. Users who just want to install
or update should follow the README (Docker quickstart, "Choosing an
image tag", "Updating and rollback") instead.

## What a Release Is (and Isn't)

- **Release:** a `vMAJOR.MINOR.PATCH` git tag. Tagging publishes the
  stable Docker image to GHCR
  (`ghcr.io/sabaatworld/reolink-unifi-protect`, public) and creates a
  GitHub Release whose notes come from `CHANGELOG.md`.
- **Snapshot:** every push to `main` automatically publishes the
  `:edge` and `:sha-<short>` images. Snapshots have no changelog, no
  GitHub Release, and are unsupported test builds. Their `--version`
  is derived (e.g. `1.0.0+5.ga1b2c3d`); a release prints its exact
  tag (`1.0.0`). Untagged local/native builds simply report the
  committed version — only Docker snapshots get derived versions.
- **No native bundles.** GitHub never publishes prebuilt native
  artifacts. Native installs check out a tag and build on the host
  with `deploy/native/build-release.sh` as before (see
  `deploy/native/README.md`).
- **Tags are immutable.** Never move or delete a published tag. A bad
  release is superseded by a patch release; users roll back by
  pinning the previous exact image tag/digest.

## Choosing the Bump: Simple Rules

Read the diff since the last tag (`git diff <last-tag>..HEAD`, plus
`git log --oneline <last-tag>..HEAD`) and apply in order — first
match wins:

1. **Breaking for existing installs → major** (`1.0.1 → 2.0.0`):
   a flag/env var/unit option renamed or removed, a default changed
   so users must act, Protect/camera support dropped, re-adoption
   required.
2. **New user-visible capability, nothing removed → minor**
   (`1.0.1 → 1.1.0`): a new flag, new camera/model support.
3. **Everything else → patch** (`1.0.1 → 1.0.2`): fixes, internal
   cleanups, transparent dependency updates.
4. **Docs/tests only → no release** (snapshot only).

Guardrails:

- Unsure between two levels → **round up**.
- Write one justification sentence in the release notes, e.g.
  "1.1.0, not 1.0.1: adds the new flag; nothing removed".
- An agent never cuts a **major** on its own initiative. If the rules
  point to major, stop and get the owner's go-ahead first (the script
  enforces this with `--confirm-major`).
- An explicit owner instruction ("cut a patch release") overrides
  the rules.

## Changelog

`CHANGELOG.md` follows Keep a Changelog: `Added / Changed /
Deprecated / Removed / Fixed / Security`, empty sections omitted,
breaking changes called out in major releases. The cutter (usually an
agent) drafts the `[Unreleased]` section **at release time** from the
full diff since the last tag, in plain user language — contributors do
not add entries change-by-change. End the section with an
evidence-based line, e.g. `Tested with: Protect 7.3.70, E1 Outdoor Pro
firmware …` or `Not tested: …`. Never invent a tested-with claim; CI
only appends the Docker pull lines and image digest to the notes.

## Cutting a Release (Checklist)

1. Read `git log --oneline <last-tag>..HEAD` and the diff stat;
   classify with the rules above and write the justification sentence.
2. Draft the `[Unreleased]` changelog section (above). Commit it —
   the script requires a clean tree on `main`, up to date with
   `origin/main`.
3. Run the tests and lint (the script re-runs the test suite as an
   early local gate, and the image workflow additionally gates
   publishing on the reusable `ci.yml` + `container-check.yml` jobs;
   mirror CI's pre-commit):
   `python3 -m pytest tests/ -q` and `pre-commit run --all-files`
   if available.
4. Dry run and read the summary:
   `scripts/cut-release.sh <patch|minor|major> --dry-run`
   (add `--confirm-major` for majors, only with the owner's go-ahead).
5. Cut it: `scripts/cut-release.sh <bump> [--confirm-major]`.
   This runs the suite first (a failing gate leaves the tree clean
   and the script rerunnable), then rewrites the changelog heading,
   bumps `unifi/version.py` (the script is its only writer — never
   hand-edit that file), commits `chore(release): vX.Y.Z`, and tags
   it. `--skip-tests` exists only as a dry-run/local escape hatch —
   never for a pushed release. `--push` belongs to this initial
   run only.
6. Push only on instruction. If step 5 ran without `--push`, push
   exactly two refs — `git push origin main && git push origin vX.Y.Z` —
   and never re-run the script to push (it would compute the next
   bump and fail the changelog gate).
   **Partial-push recovery:** if one push succeeded and the other
   failed, push only the missing ref. Never rerun the script (the
   changelog section is already renamed) and never move the tag.
7. Verify when CI finishes:
   - image workflow green, release job created the GitHub Release;
   - mechanically diff the release body
     (`gh release view vX.Y.Z --json body`) against
     `python3 scripts/extract_changelog.py X.Y.Z` plus the appended
     pull/digest lines;
   - the GHCR package is **public** (one-time setting; anonymous
     pulls fail until then);
   - anonymous pull works: `docker pull ghcr.io/sabaatworld/reolink-unifi-protect:X.Y.Z`;
   - the release carries the `docker-compose.yml` and `.env.example`
     assets (the no-clone install files) — `gh release view vX.Y.Z --json assets`;
   - the image reports the exact version:
     `docker run --rm --entrypoint unifi-cam-proxy ghcr.io/sabaatworld/reolink-unifi-protect:X.Y.Z --version`;
   - `:latest`/`:1` resolve to the same digest as the exact tag.

First release of this fork: **v1.0.0**, cut from the squashed fork
history (the inherited `0.3.0` was never released by this fork).
