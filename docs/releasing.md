# Releasing

Releasing is the user's call. Read this before running anything in it.

## `just release-prep` is irreversible past the PR merge

`just release-prep <version>` runs `just lint-all` and `just test-all`, stamps `CHANGELOG.md`,
resets an existing `release/v<version>` branch to `main`, force-pushes it with lease, pushes a
`vX.Y.Z-rc.N` tag, and opens a pull request.

CI on `main` is required too, and the script waits for it while the local checks run. Nothing is
pushed before it has passed. `main` must be pushed, and the release is made from the commit `main` was
on when the script started. `--skip-checks` skips the local run, not CI. `scripts/wait-for-main-ci`
does the waiting. When only `.dogcats/` changed since the last CI run, it uses that run, because
`ci.yml` does not run for such a push.

The branch work happens in this clone rather than in a worktree. The tree has to be clean, and
the script checks out `release/v<version>` and returns you to the branch you started on.

An existing branch counts whether or not this clone has it. A remote-only branch is fetched,
because branching off `main` instead forks a sibling commit no push can fast-forward.

The tag goes out only after the branch push succeeds, and a rejected push deletes the local tag and
stops. `tests/test_release_prep.py` drives both paths against a bare local remote.

Merging that pull request fires `.github/workflows/publish.yml`. It tags `vX.Y.Z`, builds the
wheel and sdist, creates the GitHub Release with that version's `CHANGELOG.md` section as its
body, pushes the server image to GHCR, and pushes a formula commit to the
`oroddlokken/homebrew-tap` repo. The merge is the irreversible step, and it is the user's to make.

Run `just release-prep` only when the user names a version and asks for a release, and leave the
merge to them. `just next` reports the candidate patch and minor versions and changes nothing.

`publish.yml` reads the version from the branch name. It runs only for a merged pull request whose
head branch starts with `release/v`; merging the same commits any other way publishes nothing.

`publish.yml` and `ci.yml` both run `just lint-all`, the test suite and `just check-sdist`, and
each sets up its own toolchain. A step added to
one has to be added to the other, or the failure appears at release time, when the merge is
already on `main`.

## Code that passed CI is not checked again

When its checks have passed, `ci.yml` saves a marker in the GitHub Actions cache. The key is the
output of `scripts/ci-code-hash`: a hash of every tracked file except `CHANGELOG.md` and
`.dogcats/`.

The release pull request changes only `CHANGELOG.md`, so its CI run, the run after the merge and
`publish.yml` find the marker of the push to `main`, and skip lint and the tests. `just check-sdist`
always runs. Exclude a file from the hash only when no lint or test reads it.

- Without a marker, everything runs. GitHub deletes a marker that no run has read for 7 days.
- "Re-run all jobs" does not look for the marker, so it runs everything. A failed rerun does not
  delete the marker.
- A run on `main` cannot read a marker that a pull request saved.

A push that changes only `.dogcats/` does not start `ci.yml`.

## Homebrew formula

`scripts/homebrew-formula.rb.in` is the source of `Formula/ccreport.rb` in the tap repo. Edit the
template, never the formula: each release writes the whole file again. A template change reaches
brew users with the next release.

`publish.yml` runs two scripts:

1. `scripts/homebrew-bundle <tag>` builds `ccreport-homebrew-<version>.tar.gz` with the wheel and a
   `requirements.txt` that contains the versions and hashes from `uv.lock`. It is published with the
   GitHub Release.
2. `scripts/update-homebrew <tag> <tap checkout>` downloads the bundle, checks what it contains and
   writes the formula. It retries the download five times, and fails before it writes anything when
   the download is missing or wrong. Rerunning the job fixes that.

The formula installs every dependency in `install`, before Homebrew switches to the new version, so
a failed download leaves the old version working. Do not move that to `post_install_steps`. It puts
`ccreport` and `ccu` on `PATH`; `ccreport scripts` prints where the status line and hook wrappers are.

Homebrew users get the dependency versions in `uv.lock`, so a security fix in a dependency reaches
them only through a ccreport release. pip installs wheels only: before you update `uv.lock`, check
that each runtime dependency has wheels for the formula's Python version on macOS and Linux.

No workflow installs the formula. After you change the template, install it from a local tap on
macOS (`brew tap-new --no-git local/ccreporttest`) and in a `homebrew/brew` container. The macOS
check is required because Homebrew rewrites library paths only there. `RELEASE_BASE_URL` makes
`update-homebrew` read the bundle from a `file://` directory. Ask the user first: a local install
changes their brew.

The tap is a separate repo, checked out at `~/git/homebrew-tap`. The `update-homebrew` job reads
`HOMEBREW_TAP_TOKEN` from this repo's secrets — a PAT with `contents:write` on the tap. The publish
job probes that write access ahead of the tag push, so a token that can only read the tap fails
the release before anything is published.

## Rerun a failed publish

Use "Re-run failed jobs" on the publish run. The tag step accepts `vX.Y.Z` when it is already on the
merge commit, and fails when it is on another commit.

## `just check-sdist` guards the tarball

`scripts/check-sdist` fails a source distribution over 1 MiB or containing a top-level entry outside
its allowlist. The include-list in `pyproject.toml` (`[tool.hatch.build.targets.sdist]`) is what
keeps the tarball to `src/`, `docs/`, `bin/` and two files; nothing else notices that section
being loosened, and `.dogcats/` and `assets/` are what it would sweep in.

It runs on every pull request in `ci.yml`, and in `publish.yml` ahead of the tag push, because that
push is the first irreversible step. A directory that belongs in the sdist goes into the
include-list and into `ALLOWED` in the script. A cache belongs in the root `.gitignore`, which is
the copy hatchling reads.

## The GHCR image

The `publish-image` job in `publish.yml` runs after `publish` and pushes
`ghcr.io/oroddlokken/ccreport:X.Y.Z` and `:latest`, `linux/amd64` alone, built from the
`Dockerfile` at the merge commit. The version is the same `release/v` prefix strip the publish job
uses, and `docker/metadata-action` writes it into the OCI labels with the revision.

The image's CMD is the one-worker, no-reload form. `docker-compose.yml` overrides it with
`--reload` for `just docker-up`, and `tests/test_docker_image.py` fails if either side drifts.

A checkout is still the other way in: `git pull` in it tracks `main`, and the wheel and sdist
are attached to the GitHub Release as assets. Only a Homebrew install is told it is out of date —
`statusline._render_update` names `brew upgrade` and there is no other upgrade route it can
name.
