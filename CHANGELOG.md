# CHANGELOG

## [Unreleased]

### Added

- **Mistral Vibe v3.2.9 and newer reports new model calls through opt-in hooks.** The collector stores only identity, model, finish reason and token usage. Local reports need no account declaration.
- **Earlier Mistral Vibe sessions are imported from retained unified journals.** Replayed events count once, and previous cache entries survive journal rotation. A session with no recorded model change uses its own model, and its built-in subagents use their parent's; other calls with no model evidence stay `unknown` and unpriced; rotated-away calls are not reconstructed. Archive and `-A` pull remain unsupported.
- **Identified Mistral Vibe records can push to the server.** `vibe_account_uuid` in `~/.config/ccreport/vibe.toml` attributes all retained Vibe history on the machine to one stable Mistral account ID, and the shared secret `vibe_dedup_key` keys cross-machine dedup without sending raw session IDs in record fields. Machines dedup only when they share that key; account changes need a full push, while a file missing an identity or key is not offered at all and stays pending. The key is write-once for a server's Vibe history. The push protocol is now 8, so update the server first. Records missing either setting or a verified model price stay local, and the push output names the missing setting or model. Mistral Large 4 and Mistral 5 Flash use their official launch prices, including cached input; a server needs this version too, then a full push from each machine to price any records it already stored.
- **The server dashboard has a Today panel at the top**, with today's spend against your average day, the spend by hour, the top projects and the running limits.
- **Drag across days on the server dashboard's Daily chart to filter the whole page to them.** The total, accounts, tiles and breakdown tables then cover only those days. The dates are in the URL, so you can reload or share the page, and links to a project, model, account or machine keep them. "Clear selection" or a double-click goes back to the full range.
- **The server has a year breakdown and a page for each year**, such as `/year/2026`. The current year's plan cost is counted to the end of this month.
- **Day, week, month and year pages link to the previous and next one.** Project, model, account and machine links on them open for the same dates.
- **Select days on the server dashboard by swiping across the chart, or with two date fields.**
- **Limits shows the windows running now as tiles**, with how full each one is and when it resets.
- **The server's project list has a filter field.**
- **The Speed page can be filtered by account and project.** The filter is in the URL and the range links keep it.
- **The server dashboard's breakdown tables and a limit window's model table have an Output tokens column.** The Tokens column is now called Total tokens, and a line above the tables says what it contains.
- **A machine's page has a Retire button** that revokes all its tokens and keeps its records.

### Changed

- **`ccreport server push` and `sync` print one short line for each reason records were not sent**, such as `171 Vibe records not sent: unknown model`, and one line with the number of import warnings. `ccreport server status` explains each reason and how to fix it.
- **Vibe import notes print only with `--debug`.** Normal reports omit them; other tools' import notes and unrelated Python warnings are unchanged.
- **`ccreport wrapped -A` ranks Top models across all your machines**, and the other `-A` reports name the models that the other machines used. Update the server first, then the machines: an updated machine stops pushing to a server that is not updated, and its first pull afterwards fetches the models.
- **`ccreport model -A` includes your other machines**, and its total matches the other `-A` reports. With `--json`, each entry has `pulled` and its number of `calls`.
- **Day, week, month and year tables are newest first**, and a breakdown with a single row is now a link under the total.
- **The dashboard's Daily chart is taller, beside the total, and stacks accounts** so a bar is the day's total.
- **Detail charts:** four are in two rows of two, "Tokens by kind" has a log scale, and a limit window's fill chart goes to 100% and to the reset.
- **Machines, Accounts and Projects are tabs under Settings.**
- **Amounts are in English format in every browser.** Dates still follow the browser.
- **Limits shows each window's peak as a bar beside the number**, amber from 50% and red from 80%.
- **Weeks are written as their first and last day**, and model totals stand out on the Speed page.
- **`ccreport server status`, `--help` text and the server's page hints use plain verbs.** The label before the record count in `ccreport server status` is now `stores`, so a script that reads the old label has to change. Off the allowed networks it says `not pushing`, and `ccreport archive` lists the purged files it leaves alone as `Not folded`.

### Fixed

- **A push never replaces a file with only part of its rows.** A file with an uncovered record or turn, an unusable Vibe identity, an unpriced Vibe model, or a disabled-source record is left out or skipped whole, so stored rows cannot be erased by a partial replacement. Rejected and unchanged-fingerprint retries keep their replacement state, uncovered turns are reported with the `ccreport adopt` hint, and unpriced Vibe records are counted with their models named.
- **A quota that Claude resets early starts a new row** in `ccreport limits` and on the server. The status line's pace, `ccu`'s and the week's cost count from the reset too.
- **TOTAL in `ccreport project` and `ccreport session` covers everything**, not only the rows shown. A row such as `123 other projects` has the rest, and the percentages are of the whole. This applies with `--server` too.
- **The server refuses forms sent from other sites.** A script that posts to one of its pages has to send `Origin` with the server's address. Pushes and pulls are not affected.
- **Text fields have visible borders**, and table and page headers line up with what is under them.
- **"Value vs plan" no longer shows more kroner saved than the total**, and a month or year that is only partly on the page is compared with the plan for those days.
- **Charts on the server's detail pages start at zero**, their first and last bars are whole, an account keeps its colour, and "Other" is grey.
- **The server's pages no longer scroll sideways on a phone.**
- **Project, model, tool and machine pages no longer compare one part of the spending with the whole plan** in their month and year tables.
- **Table rows are easier to tap on a phone**, and dates stay on one line.
- **A project, model, account, machine or tool that doesn't exist gives a "not found" page** instead of one that shows $0.00.
- **Every server page has its own browser title**, and names can be edited on a phone without scrolling sideways.
- **The server's day page shows work in the right hours on days the clocks change.** After the change, everything on the page was one hour off.
- **The server's date ranges start and end at midnight after the clocks change.** For as long after the change as the range is long, the first day started an hour too early or too late, so an hour of work was left out or counted too much.
- **The status line's context limit follows your auto-compact window.** It used to assume compaction near 967k on every 1M model. With an 850k window it now shows 817k, which is about where Claude Code compacts, and with nothing configured it shows 367k. It also picks up `CLAUDE_CODE_AUTO_COMPACT_WINDOW` and `--autocompact`.

### Development

- **`just release-prep` requires green CI on `main` before it pushes a tag.** It waits for CI while the local checks run, and releases the commit `main` was on when it started. `main` must be pushed, and `--skip-checks` skips only the local checks (closes ccreport-p30a).
- **CI skips lint and the tests for code that already passed.** A release pull request changes only `CHANGELOG.md`, so a release runs them once on GitHub instead of four times. "Re-run all jobs" still runs everything, and a push that changes only issues starts no run.
- **`just audit` checks the dependencies for known vulnerabilities**, and GitHub runs it on every push to `main` and once a week.
- **The server in the Docker image can no longer change its own code**: root owns the source and the packages.
- **`just test-all` fails below 85 percent coverage**, `just TEST_WORKERS=3 test` runs with fewer workers, and pyright runs in the version that uv.lock has, locally and in CI.
- **`just compare FOLDER` shows variants of a server page side by side**, so you can choose a design by eye. It is read-only, so a click in a panel cannot change the server. `scripts/compare_pages.py` is a copy of a tool from another repo and is not edited here.
- **`just lint-all` and CI also run ty, pinned to 1.5.0.** Pyright still runs, and `just lint-ty` runs ty alone (closes ccreport-3n9c).

## 0.4.2 (2026-12-24)

### Added

- `ccreport merge --kind cwd_glob PATTERN TARGET` groups working directories by a shell-style pattern. For example, `ccreport merge --kind cwd_glob '/tmp/build-*' builds` groups temporary build directories under `builds`.
- `ccreport wrapped --exclude PROJECT` folds matching projects into the `Other projects` row, so their names stay out of a screenshot while their spend still counts. It matches any part of the name, can be repeated, and combines with `--as`, `--hide-projects` and `-A`.
- `ccu --help` prints the usage line and exits 0. It used to fail with exit code 2.

### Changed

- On the first run after upgrading, ccreport groups worktrees with their checkout and Claude Code scratchpads with their project when it can identify the original directory. It also updates records from purged logs that kept a working directory and have no stored remote. The server keeps the old project names until you run `ccreport server push --full` on each machine.

### Fixed

- **A failed download no longer breaks a Homebrew upgrade.** `brew upgrade` now installs the dependencies before it replaces the old version, so the old `ccreport` keeps working if the download fails. Homebrew installs also get the exact dependency versions ccreport was tested with.

### Security

- **ccreport no longer uses orjson, which has four unpatched vulnerabilities.** It now reads session logs with meteorjson, a fork of orjson with all four fixed.

## 0.4.1 (2026-12-21)

### Added

- **`ccreport wrapped --as <server>` shows only what that server is told.** It reads the server's `allow` and `exclude` lists from push.toml and folds every project the server gets unnamed into one `Other projects` row, so the spend still counts but neither the names nor how many projects there were appear. Pick the server by any unique part of its URL: `--as home` for a screenshot of your personal projects, `--as work` for the work ones.
- **`ccreport wrapped` has a 5-hour limit card, and both limit cards show how fast you got there.** The new card counts how many of the 5-hour windows seen on this machine hit 100%. Each card then gives the fastest time from a window opening to 100% or, if none got there, how close the fullest one came and how long it took.

### Fixed

- **Opus 5.6 and Sonnet 5.6 are priced at their own rates.** Without a price of their own they were charged as Opus 5 and Sonnet 5, which put Opus 5.6 input and output 25% too high and overstated cache reads on both. A server needs this version too, and then a `ccreport server push --full` from each machine to reprice the records it already stored.

## 0.4.0 (2026-12-20)

### Added

- **`ccreport wrapped` prints your year in slop.** It recaps the last 12 months: tokens, top models and projects, busiest day, streaks, peak hour, value against the plan price, weekly limits and a persona. `--year`, `--from` and `--to` pick another range, `--hide-projects` numbers the projects for a screenshot, and `-A` adds the account's other machines.

## 0.3.0 (2026-12-18)

### Added

- **The status line shows the session name on its own last line.** It is the name other Claude sessions address this one by. `CLAUDE_STATUSLINE_SESSION_NAME=0` hides it.

### Changed

- **The first run after updating re-parses the session logs once.** `scan.py` changed (the push now refreshes through `scan.refresh_cache`), and any change there clears the parsed cache for logs still on disk. Records from logs Claude Code already deleted keep their costs.

### Removed

- **`ccreport migrate` and the automatic move off the old paths are gone.** The cache, snapshots and config left their dotfiles-era and `~/.cache/ccreport` paths in August. A machine that still holds data there now needs a manual `mv` to `~/.local/share/ccreport/` and `~/.config/ccreport/`.

### Fixed

- **The server's Accounts page shows "Ended" for a plan that has stopped.** It showed "Declare", the same as an account no plan was ever entered for.

## 0.2.2 (2026-11-11)

### Added

- **Local reports show progress while updating logs and a dated saved report after a day without indexing.** Warm runs keep a single report; JSON and pipes stay clean. Startup timings are saved beside the cache, and `--debug` prints them to stderr.

### Fixed

- **The "Cached report" heading prints in plain bold.** The date and time in it were coloured like numbers in a table.
- **Claude Fable 5.2 and Mythos 5.2 are priced at $8/$40 per MTok.** They were priced as Fable 5, at $10/$50. Cache write is $10 and cache read $0.20.
- **Claude Fable 5.1 and Mythos 5.1 cache reads are priced at $0.25 per MTok.** They were priced as Fable 5's, at $1.00, which put 5.1 cache-read spend at four times what it cost.
- **Claude Sonnet 5.5 cache reads are priced at $0.10 per MTok, and Opus 4 and 4.1 at $15/$75.** Sonnet 5.5 was priced as Sonnet 5, whose cache reads are $0.20. Opus 4 and 4.1 had no price, so their calls counted as zero with a warning.
- **1-hour cache writes are priced at 2x the input rate, and fast-mode calls at their fast price.** Every cache write was priced at the 5-minute rate (1.25x input), which put 1-hour writes 37.5% low; the split comes from the log's `cache_creation` counts. A call whose log says `speed: fast` is multiplied by its model's documented fast rate, 2x on Opus 4.8, Opus 5, Opus 5.5, Fable 5.2 and Mythos 5.2, cache tokens included. The push protocol moves to 6 to carry both, so **deploy the server before upgrading any machine**: a machine on 6 pushing to a server on 5 is refused and stops pushing until `ccreport server push` is run by hand. Each machine then re-sends its whole corpus once, so the server re-prices what it already holds.

### Development

- **Dependencies move to latest: fastapi 0.143.5, orjson 3.13.0, ruff 0.17.1 and pyright 1.1.414.**

## 0.2.1 (2026-10-15)

### Added

- **`sources` in `ccreport.toml` and `CCREPORT_SERVER_SOURCES` on the server leave Codex or OpenCode out.** Both list the tools to read, default to all three and always include Claude Code. On a machine, a tool left out is not looked for, so its logs are not parsed, and every report and push leaves out what the cache already holds for it. The server skips that tool's files at ingest without asking the client to resend them, and leaves already-stored rows out of every page and report. Nothing is deleted on either side, so putting a name back restores the history. If the push privacy settings changed while a tool was off, run `ccreport server push --full` after switching it back on so the server picks up the new project names.

### Development

- **The status line energy benchmark sees its push child on every run.** Against a closed port the child had nothing to send and no account to pull for, so it made no request and was gone in 50 ms, under one `ps` sample beside a parallel test run, which failed `test_a_cold_render_is_seen_spawning_both` under `just test`. The bench home now seeds one account capture so the push posts, its push target holds the connection for a second before closing without a byte, and the render gets XDG roots of its own under the bench HOME rather than whatever the shell exports.

## 0.2.0 (2026-10-15)

### Added

- **`ccreport speed` shows how fast each model answered.** For each model, by day, ISO week or month (`--by`, default week) and over the whole range, it shows the request count, median and p90 latency, median turn time and median output tok/s. It takes `--since`, `--until`, `--project`, `--account` and `--json`. The session log has no latency field, so a request is timed from the user line it answered to the last block of its reply. That span includes queueing and prefill, and tok/s counts only replies of 100+ output tokens. Days folded by `ccreport archive` keep sums rather than samples, so a cell that includes one shows means instead of medians and is marked `†`. The cache migrates and re-parses the logs once.
- **`CLAUDE_STATUSLINE_TOK_S=1` adds the session's latest output rate to the status line.** It shows the tok/s of the newest finished reply of 100+ tokens, subagent logs included. The value comes from the incremental read the status line already does for the session cost. It is off by default.
- **The server's new `/speed` page compares models across machines.** A push now sends each request's span and each turn's duration. For the range toggle, the page shows calls, the share of them that were timed, median and p90 latency, median tok/s and median turn time per model, with one row per machine under a model when more than one machine contributed. A call two machines both pushed is timed once. The server stores no timing for rows it already holds, and archived files are never pushed, so run `ccreport server push --full` to time the files still on disk.
- **Codex sessions are counted beside Claude Code's.** `ccreport` reads the rollouts under `CODEX_HOME/sessions` and `archived_sessions` (default `~/.codex`) into the same cache, prices them at OpenAI's Standard API list rates for the models it has verified, and shows them in the daily, monthly, project, session and account reports under the ChatGPT account ID the rollout names. A call with no account ID stays on the machine and is never pushed. A model with no verified price keeps its tokens and shows as unpriced rather than free, and the report says how many calls that is. Cache reads are a subset of input and reasoning a subset of output, so neither is counted twice. Rollouts that carry only the older cumulative `token_count` events are skipped with a note. Files holding Codex records are held back from `ccreport archive`. The cache re-parses the logs once.
- **OpenCode sessions are counted too.** `ccreport` reads OpenCode's SQLite store under `$XDG_DATA_HOME/opencode`, one unit per session, and falls back to the older JSON store only when the database is absent. Provider and model stay apart: `ccreport model` labels a row `model (provider)`. OpenCode's own reported dollar figure is kept beside ccreport's API valuation and never replaces it. A snapshot that cannot be read keeps the cached history rather than replacing it with nothing. V2 `session_message` storage is not supported yet.
- **`ccreport model` and `ccreport tool` split usage by model and by originating tool, and every report takes `--tool claude|codex|opencode`.** The server answers the same two kinds and the same filter, and the dashboard gained a `tool` dimension. Import notes from the external tools print once, after the report, scoped to `--tool`. Claude's quota windows, the status line's cost windows, `ccreport limits` and the pull stay Claude-only.

### Changed

- **Push protocol 5: update the server before its clients.** The ingest payload gained a span on each record and a `turns` list on each file (protocol 3), then each record's tool, thread, reasoning tokens, provider and reported cost (protocols 4 and 5). The server dedups per (account, tool, key) and migrates its records once. A server older than this refuses the client with 409, and the push stops until the server is updated. An older client keeps pushing to a new server, and its rows are stored without the new fields.

## 0.1.5 (2026-10-08)

### Fixed

- **Claude Haiku 5.5 is priced instead of counted as free.** `claude-haiku-5-5` matched no price key, so every call (subagents included) was stored at $0 and read as idle time. It now costs $0.10 input, $0.50 output, $0.125 cache write and $0.01 cache read per MTok, and $0.50/$2.50/$0.625/$0.05 once a prompt passes 100k tokens. That tier covers the whole prompt: once input, cache write and cache read together pass 100k, every token in the call is billed at the higher rate, output included. Models with the older per-type 200k tier price exactly as before. The status line's per-file cost cache re-scans once. The server prices records when they arrive, so after it runs this release, a `ccreport server push --full` reprices Haiku 5.5 rows it rejected or holds.

## 0.1.4 (2026-09-22)

### Added

- **Claude Opus 5.5 has its own price: $4 input, $20 output, $5 cache write and $0.20 cache read per MTok.** Until now `claude-opus-5-5` substring-matched the `claude-opus-5` key and was charged at Opus 5's $5/$25. Adding the key alone would have reversed the error, because the lookup walks periods newest-first and `claude-opus-5` is a substring of the new key. It now takes an exact key from any period before it tries a substring, so Opus 5 keeps its own price. The status line's per-file cost cache re-scans once. The server prices at ingest, so after it runs this release, a `ccreport server push --full` reprices Opus 5.5 rows it already holds.

### Fixed

- **A push no longer sends records under a placeholder account.** A cache whose `account_events` table does not reach back to a record stamped it `"unknown"`, and the server grouped those rows as an account of their own — one cold-cache run put 80,078 records and $4,256 of real spend under a name no alias reaches. `push._attribution` is now the one place the record, sample and Extra-reading builders resolve an account, and a row it cannot attribute stays on the machine. A file whose every record is uncovered is left out of the batch rather than offered empty, because the server replaces what it holds per (machine, path); a file the log covers in part sends that part. `ccreport server push` reports the count it left and names `ccreport adopt`.

### Changed

- **The Homebrew formula runs on `python@3.14`, the interpreter `dogcat` already uses.** With `python@3.13` and `python@3.14` both installed, each patch release of either left its unbottled dependents outdated, and `brew upgrade` skipped them with a warning. One interpreter means one `brew reinstall` after a bump covers all three tools. `requires-python` stays `>=3.13`.

## 0.1.3 (2026-09-06)

### Development

- **No test reaches the live Norges Bank API, and none reads another test's rate store.** `server.factory.create_app` points `exchange._store` at the server database it opened and nothing put it back, so a test that built an app left every later test on the same xdist worker saving rates to the isolated cache and loading them from a closed database in a previous test's `tmp_path`. `ccreport.main` calls `exchange.start_prefetch()` before the corpus load, and six CLI tests put a Norges Bank request on a daemon thread that outlived them. `tests/conftest.py` now restores the store per test, returns `None` from `start_prefetch` unless a test asks for `live_prefetch`, and takes `urlopen` away for the whole session rather than per test — a daemon thread runs after a function-scoped patch is undone. The block raises a `RuntimeError` subclass, since `exchange._fetch_api` catches `OSError` and reports it as an API with nothing to say.

## 0.1.2 (2026-09-05)

### Added

- **A wheel install reaches the status line and the quota guard.** `ccreport-statusline` and `ccreport-quota-guard` join `ccreport` and `ccu` on `PATH`, and the four wrappers Claude Code's settings.json points at ship inside the package at `ccreport/scripts/`, off `PATH` because a hook takes a path rather than a command. `ccreport scripts` prints where they landed. Both wrappers resolve the checkout layout and the installed one, and in an install they run the interpreter that owns the package rather than the first `python3` on `PATH`, which can be older than the package needs.

### Changed

- **The update line reports a Homebrew install and names `brew upgrade`.** It compares `importlib.metadata.version` against the newest `vX.Y.Z` release tag, which is what the tap's formula is rewritten for, and renders `run 'brew upgrade oroddlokken/tap/ccreport'`. A keg is matched on a `Cellar/ccreport` pair in the resolved package path, so `/opt/homebrew`, `/usr/local` and linuxbrew all answer without running `brew`. A checkout, a `uv tool install` and a bare wheel each update by a route this cannot name, so none of them checks at all — no line, no request.

### Removed

- **`ccreport update` and `ccreport update --pull`.** Nothing updates itself now: the fast-forward and the origin/master compare behind it are gone, and a checkout pulls with git like any other. The status line's `CLAUDE_STATUSLINE_UPDATE` toggle and its twice-a-day detached check stay, against the release tag instead of a commit count.

## 0.1.1 (2026-09-05)

### Fixed

- **A pool connection is closed by the thread that opened it.** A worker thread that ends drops its `threading.local` storage, and the connection went with it — finalized by the GC rather than closed. A holder now sits in that storage and closes on the thread's own teardown, the only thread sqlite3 permits a close from; the suite went from 1758 warnings to 8.

### Development

- **`brew install oroddlokken/tap/ccreport` installs `ccreport` and `ccu`.** The `update-homebrew` job in `publish.yml` rewrites the wheel URL and sha256 in `Formula/ccreport.rb` on every release, and the publish job probes the tap token's write access before the tag goes out. The job downloads the wheel to a file and retries on `curl -f`'s exit code: GitHub's 404 body for an asset that is not yet available digests to a real sha256, and a formula carrying that digest fails every `brew install` until the tap is edited by hand.

## 0.1.0 (2026-09-05)

### Development

- **A merged `release/vX.Y.Z` pull request is a release.** `.github/workflows/publish.yml` runs the checks, tags `vX.Y.Z`, builds the wheel and sdist, publishes the GitHub Release with this file's section as its body, and pushes `ghcr.io/oroddlokken/ccreport:X.Y.Z` and `:latest` for linux/amd64. `just release-prep <version>` opens that pull request; `just next` names the candidate versions. The version comes from the tag through hatch-vcs, and `just check-sdist` fails a tarball that grew past 1 MiB or picked up an entry outside the include-list.
- **Every pull request runs lint, tests and the sdist check on GitHub** through `.github/workflows/ci.yml`, with pyright pinned to the version uv.lock resolves and dependabot grouping the action bumps weekly.
- **The Dockerfile's CMD runs one worker with no reloader**; `docker-compose.yml` overrides it with `--reload` for `just docker-up`, and `tests/test_docker_image.py` fails if the pair drifts.
- **`tools/make_synthetic_logs.py` writes a Claude Code session-log tree** the reader parses end to end, so the suite passes on a machine that has never run Claude Code.
