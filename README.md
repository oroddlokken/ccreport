# ccreport

Token usage and cost reporting for Claude Code, Codex, OpenCode and Mistral Vibe,
plus a Claude Code quota dashboard and status line over the same cache.

`ccreport` and the status line work off the JSONL session logs Claude Code
already writes under `~/.claude/projects/` (or `~/.config/claude/projects/`).
The reports also read Codex rollouts under `$CODEX_HOME/sessions/` and
`$CODEX_HOME/archived_sessions/`; `CODEX_HOME` defaults to `~/.codex`.
OpenCode reports read its local SQLite database under
`$XDG_DATA_HOME/opencode/` (default `~/.local/share/opencode/`). Mistral Vibe
reports read retained journals under `$VIBE_HOME/logs/session/unified/` and
opt-in hook events under `$XDG_DATA_HOME/ccreport/vibe-hook/` (default
`~/.local/share/ccreport/vibe-hook/`).

## Install

```bash
brew install oroddlokken/tap/ccreport
```

That puts `ccreport`, `ccu`, `ccreport-statusline`, `ccreport-quota-guard` and
`ccreport-vibe-hook` on `PATH`. The four shell wrappers `settings.json` points at
ship beside the package rather than on `PATH`, because Claude Code's
`settings.json` takes a path and not a command; `ccreport scripts` prints them,
one per line, the status line's first.

Every `/path/to/ccreport/bin/...` below is one of those lines on a wheel
install and the checkout's own `bin/` otherwise. Editing the modules wants a
clone; see [Install from a checkout](#install-from-a-checkout).

## Status line

![status line under a Claude Code session, showing model, context, quota and cost windows](assets/statusline.png)

Model, context fill, session and weekly quota, cost windows, git state.

Segments are toggled with `CLAUDE_STATUSLINE_*` environment variables, `1` on
and `0` off. The full list, with defaults, is the module docstring of
`src/ccreport/statusline.py`.

`settings.json` can name `ccreport-statusline` directly, and every segment then
renders at its module default. `bin/statusline-command_x.sh` reads each toggle
as `${VAR:-default}` instead, so a wrapper of your own that exports them and
hands over takes precedence. Keep that wrapper outside the checkout and your settings
survive every `git pull`:

```bash
#!/usr/bin/env bash
# ~/.claude/statusline-wrapper.sh — chmod +x

export CLAUDE_STATUSLINE_HOSTNAME=1
export CLAUDE_STATUSLINE_DOGCAT=1
export CLAUDE_STATUSLINE_SCOPED_MODE=always

# "$@" is the arguments Claude Code passes; the JSON arrives on stdin,
# which exec leaves alone.
exec bash /path/to/ccreport/bin/statusline-command_x.sh "$@"
```

Point Claude Code's `settings.json` at that wrapper:

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash /path/to/statusline-wrapper.sh"
  }
}
```

The status line imports nothing outside the stdlib, so any `python3` runs it;
it works before `uv sync` has. Quota percentages are refreshed by a detached
process, so a fresh reading is shown on a later render.

### The hooks

Two per-session files under `TMPDIR` store what a render read, and two hooks
delete them when that data has changed. Both need `jq`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash /path/to/ccreport/bin/clear-statusline-memo.sh"
          }
        ]
      }
    ],
    "ConfigChange": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash /path/to/ccreport/bin/clear-statusline-cache.sh"
          }
        ]
      }
    ]
  }
}
```

`clear-statusline-memo.sh` deletes the memo, whose
`--dangerously-skip-permissions` verdict comes from the argv of the claude
process that launched the session id. `--resume` reuses that id under new argv,
and `SessionStart` takes no matcher — it fires on startup, resume, clear,
compact and fork alike, which is every moment that verdict can change.

`clear-statusline-cache.sh` deletes the fetch cache, which contains the `sbx`/`!sbx`
badge and the segments the `CLAUDE_CODE_STATUSLINE_*` toggles switch on for 15
seconds. Both are read out of settings files, so `ConfigChange` is what puts an
edit on the next render rather than 15 seconds later. It leaves the memo in
place: the DSP verdict is not a settings reading.

Neither hook prints anything — a `SessionStart` hook's stdout is appended to the
session's context — and both exit 0 on anything they cannot parse. Exit 0 does
double duty in the `ConfigChange` one: exit 2 there blocks the settings change
itself.

### The quota guard

`bin/quota-guard.sh` stops a session before it crosses into extra usage. Point
the hooks at the wrapper rather than at `ccreport-quota-guard`: the arming gate
below is in the wrapper, and this runs before every tool call. Wire it to both
events; the verdict is the same for either, and only which turn it halts
differs:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash /path/to/ccreport/bin/quota-guard.sh"
          }
        ]
      }
    ],
    "PreToolUse": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash /path/to/ccreport/bin/quota-guard.sh"
          }
        ]
      }
    ]
  }
}
```

Wiring it arms nothing. `CCQUOTA_STOP` does, and the hook exits before any
interpreter starts while it is unset, so a session without it pays one bash
spawn per prompt. The environment is read at launch, which makes a launcher the
way to use it:

```bash
alias claude-capped='CCQUOTA_WARN=85 CCQUOTA_STOP=95 claude'
```

The 5-hour and weekly windows take lines of their own, and every window without
one stays on the global pair:

```bash
CCQUOTA_WARN_SESSION=89 CCQUOTA_STOP_SESSION=99 \
CCQUOTA_WARN_WEEK=75    CCQUOTA_STOP_WEEK=85    claude-capped
```

`CCQUOTA_STOP` is still the whole switch — a per-window variable on its own arms
nothing. Sonnet and the scoped model limit have no override; the global pair
covers them. `ccap` in the dotfiles checkout wraps this as `-s` and `-w`, each
taking the stop percentage and deriving its warn ten points below.

Over the warn line, the hook returns one `systemMessage` per window instance rather than
per prompt. Over the stop line the hook answers `continue: false`, which halts
the turn and leaves the session open for input — `UserPromptSubmit` before the
prompt reaches the model, `PreToolUse` at the next tool call of a turn already
running. No hook can exit the CLI, and the reason reaches you rather than
Claude.

Hook input contains no quota data, so the readings come from what a render
stored: the stdin S/W percentages in a per-session `TMPDIR` file, and Sonnet and
the scoped model limit from the usage row. Each source is trusted for as long as
its own cadence: 15 minutes for the stdin reading a slow render writes, an hour
for the API-only quotas, whose fetch the render skips while nothing on the line
needs them. Where two sources disagree the hook uses the fuller reading.

An unknown reading blocks, and the message names `CCQUOTA_STOP` as the way out —
unset it and relaunch. A quota the API nulls because the plan does not have it
is a different answer: not applicable, and not watched. A machine with no usage
row at all reads as unknown and blocks every prompt, so arm the guard on
machines whose status line is running.

The quota is per account; this stops the sessions on this machine that have the
variable, and nothing else.

## ccreport

![ccreport's daily, monthly and project tables in a terminal](assets/ccreport.png)

```bash
ccreport                                    # every report, all history
ccreport daily --since 20260201 --breakdown
ccreport monthly
ccreport project --limit 10
ccreport session --limit 10
ccreport model --tool codex                 # model, tokens and API value
ccreport model --tool opencode              # OpenCode models and token usage
ccreport model --tool vibe                  # Mistral Vibe models and token usage
ccreport tool                              # totals by tool
ccreport daily --tool claude                # select one tool
ccreport --tool codex --json                # local calls, including reasoning metadata
ccreport limits -w session                  # rate-limit window history
ccreport wrapped                            # your year in slop, last 12 months
```

Interactive local reports show a temporary status while updating logs. When
the last index is unknown or at least a day old, a matching saved report appears
with its date, followed by the updated report. Warm runs, JSON and pipes show
only the final report. The saved report (`report-preview.json`) and startup
timings (`startup-timings.json`) live beside `cache.db`, normally in
`~/.local/share/ccreport/`. `ccreport --debug` also prints timings to stderr;
see the [calculation reference](docs/calculation-reference.md#13-interactive-report-startup-and-diagnostics)
for details.

`ccreport wrapped` is a recap to screenshot: top models and projects, busiest
day, longest streak, peak hour, value against the plan price and a persona.
`--year 2026`, or `--from` and `--to`, picks another range; the last day is
included. `--hide-projects` prints Project 1, Project 2 and so on instead of
names. `--as <server>` names only what that push.toml server is told, matched
on any unique part of its URL, and folds the rest into one `Other projects` row:
`--as home` for the personal projects, `--as work` for the work ones.
`--exclude <project>` folds projects into that row by name, matched on any part
of it, and can be repeated; their spend still counts. `-A` adds what the account
spent on its other machines, as last pulled.

Costs are priced per record from a pricing table in `src/ccreport/pricing.py`,
deduplicated by the log's own `message.id`/`requestId`, and grouped into
projects by git remote, then repo-root path, then directory name. A worktree
under `<repo>/.worktrees/` or `<repo>/.claude/worktrees/` takes the same
project name as its checkout, even after the worktree is deleted. A Claude
Code scratchpad (`/tmp/claude-<uid>/<encoded cwd>/...`) joins its project
when the filesystem and logged paths identify a single directory.
Use a manual rule for other renames.

```bash
ccreport overrides
ccreport merge company company-platform  # company's records report as company-platform
ccreport merge --kind cwd_prefix ~/work/old-checkout company
ccreport merge --kind cwd_glob '/private/var/folders/*/T/batch-*' company  # every mkdtemp(prefix="batch-")
ccreport unmerge company
```

Rules apply in the order they were added and the first matching rule is used. A
`cwd_glob` pattern matches the whole working directory, and its `*` also
crosses `/`, so it takes the directories it names and everything under them.

Codex calls appear in the same reports as Claude Code. The reader counts each
`token_usage_record` once by response ID, including subagents and automatic
reviews; the cumulative `token_count` events alongside them are not additional
calls. Cached input is shown separately from ordinary input, and reasoning is
already part of output. JSON preserves the reasoning count, originating tool,
thread ID and logged account ID.

Codex costs are **API Standard value estimates**, not an account bill or a
subscription quota calculation. A `*` marks a partial cost total when some calls
have no verified price; wholly unpriced rows say `unpriced`, and JSON uses
`null` for those calls. `codex-auto-review`
keeps its logged model name and remains unpriced because its underlying model
has not been established. Usage before a model's verified pricing period is
also unpriced. Cache hits have a discounted API value, not a guarantee of free
subscription usage. See the [Codex calculation notes](docs/calculation-reference.md#11-codex-usage).

ChatGPT accounts come from the rollout's `creator_account_id`. Older calls
without it appear as `Codex – unknown account`; current login credentials are
not used to assign historical usage. Legacy rollouts with only `token_count`,
and calls with nonzero cache-write counts whose accounting is not yet verified,
are explicitly reported as unsupported. A missing turn context also produces
a diagnostic when model attribution needs a fallback.

`ccreport archive` retains Codex history as individual cached calls so future
price and attribution corrections remain possible. Push/server reports can
include Codex calls with known account and pricing, but Codex pull into local
`-A` reports is not supported yet. Use the server's reports for combined Codex
usage across machines. The status line, `ccu`, quota guard and `limits` continue
to use Claude Code data only.

OpenCode imports each completed `step-finish` once, keeping provider and model
metadata. SQLite is authoritative when present; the older `storage/` JSON
files are read only when the database is absent. Forked history is excluded
using the original message time, while new calls in forks and subagents count
normally. Cached input stays separate, and OpenCode's separate reasoning
count is included in output exactly once.

OpenCode costs use ccreport's API valuation where a verified price exists.
The original logged cost is retained separately: a logged zero does not prove
free usage and never overrides the API estimate. Models without a verified
rate remain `unpriced`. Accounts appear as `OpenCode – unknown account`;
provider names and current credentials cannot establish who paid for an old
call, so these records remain local and are not automatically pushed.

The supported OpenCode storage format is V1 `message`/`part` data. A database
containing V2 `session_message` data is reported as unsupported and leaves
previously cached usage intact. OpenCode request-speed and quota reporting are
not available. Import diagnostics appear as short notes after the report;
`--tool` limits those notes to the selected tool. JSON stdout stays machine-readable.
See the [OpenCode calculation notes](docs/calculation-reference.md#12-opencode-usage).

### Mistral Vibe (v3.2.9 and newer)

Mistral Vibe support reads retained v3.2.9+ journal history and opt-in hook
events for new model calls after setup. It does not import Vibe 2.x or legacy
formats. Add both hooks to `~/.vibe/hooks.toml` (or `$VIBE_HOME/hooks.toml`):

```toml
[[hooks]]
name = "ccreport-pre-llm"
type = "pre_llm"
command = "ccreport-vibe-hook"

[[hooks]]
name = "ccreport-post-llm"
type = "post_llm"
command = "ccreport-vibe-hook"
```

Restart Vibe or start a new session after editing the file.
`ccreport-vibe-hook` must be on `PATH`; Homebrew and `uv tool install .` both
install it.

The command appends one minimal JSONL event per hook call to a file per session
under `~/.local/share/ccreport/vibe-hook/` (`$XDG_DATA_HOME` changes the root).
Directories are mode 0700 and files 0600. It stores session, parent session,
turn and agent IDs, cwd, model, finish reason, token counts and collector
receipt time. It does not store the transcript path, response text, tool calls,
prompts or tool inputs. Expected payload and I/O errors go to `errors.log` in
that directory and still exit zero without stdout.

Normal reports do not print Vibe import notes. `--debug` prints them to stderr;
other tools' import notes are unchanged.

On the next `ccreport` run, `vibe_scan.py` pairs each post event with the pre
event for the same session, parent, turn, agent and cwd. Several calls in one
turn are supported. A post event's line number is its stable call identity, so
appending after a restart does not renumber earlier calls. Immediate duplicate
post deliveries count once. An unmatched or ambiguous post keeps its tokens
with model `unknown` and produces an import note; a post without usage is
skipped with a note. A partial final line is ignored on read and truncated
before the next append. A malformed complete line leaves the file's previous
cached records intact.

Vibe supplies no call ID or event timestamp in these hook payloads. Pairing
assumes events arrive in call order within each session file. The collector's
receipt time stamps the call, so local-day and pricing-effective-date
attribution are approximate. Do not rotate or truncate the collector files;
append only.

Earlier sessions are read automatically when `vibe` is enabled, from
`$VIBE_HOME/logs/session/unified/` (default `~/.vibe/logs/session/unified/`).
`vibe_history.py` uses the `core_input` completion event for each call's action
ID, usage and Unix-millisecond timestamp; the matching `action_result` is
checked but not counted twice. Changed sessions are merged with their previous
cache entries, so journal rotation does not erase calls already imported.
Cumulative session totals are used only for coverage notes: missing or rotated
segments produce a warning rather than reconstructed calls.

Historical model attribution uses an explicit completion model or a
`model_change` checkpoint. Checkpoint-derived attribution is inferred and
noted. A session whose full history has no model change uses its own model, and
a generic or built-in `explore` subagent uses its parent's. Other calls remain
`unknown`. An
`action_result` without its core completion is skipped with a note because it
has no trustworthy call timestamp.

For a session with hook events, journal calls before the first `pre_llm`
receipt are imported and later calls are left to the hook collector. This
conservative cutoff avoids guessing whether identical calls overlap. A
post-only collector, or a post event before the first pre event, makes the
history unit unreadable with a note instead of risking a double count. Keep
collector files append-only so this boundary remains recoverable.

The historical reader projects only IDs, cwd, model evidence, timestamps and
token counts from journal metadata. Response parts, tool contents, prompts and
transcript contents are not written to ccreport's cache.

Cached input and cache writes stay separate from ordinary input, and reasoning
stays included in output once. Models without a verified price remain
`unpriced`. Vibe's logs name no historical billing account, so reports show
`Mistral Vibe – unknown account` until you declare one in
`~/.config/ccreport/vibe.toml`:

```toml
vibe_account_uuid = "the-stable-mistral-account-id"
vibe_dedup_key = "a-long-random-secret-shared-by-your-machines"
```

Use the stable Mistral account ID (the `id` field in Vibe's `/users/me`
identity response), not an email address or username. You copy that value into
the file; ccreport never calls the endpoint or reads Vibe credentials. The
declaration is your attestation that this one account paid for **all retained
Vibe history on this machine**, including cached records whose logs rotated
away. It is not a timed login history. Leave it unset when that is not true;
multiple accounts need dated evidence rather than one current value.

Push also needs `vibe_dedup_key`, a long random secret you generate and copy
through a password manager to every machine whose copies should dedup. Use the
same value on those machines; different values intentionally produce different
wire keys. It is not the account ID, a server token or the redaction `salt`, and
ccreport never sends it to the server. Treat it as a secret: keep `vibe.toml` out
of any dotfiles repo and readable only by you
(`chmod 600 ~/.config/ccreport/vibe.toml`). Local reports do not need it.

Both settings also work in `ccreport.toml`, which is read for a setting that
`vibe.toml` does not have. To move them, copy the values unchanged.

Local reports and push apply the account declaration at read time, so existing
cache entries and purged-log history gain it without a schema migration. Live
files still follow the normal config-hash invalidation. Set both values before
the first push. After changing the account declaration, run
`ccreport server push --full` so files with an earlier watermark are offered
again. A file with any record missing an account, usable key or verified model
price, or any turn missing an account, is withheld whole: no partial file is
offered and its watermark does not move. The push output counts uncovered turns
and unpriced Vibe records separately, and names the unpriced models. Once the
missing setting, price or model evidence is restored, the next push offers the
whole file; use `--full` when recovering a file an earlier push acknowledged
only in part.
Malformed stored Vibe identities are treated as unusable keys rather than
aborting other files. Removing either declaration does not erase rows already
stored on a server.

Treat `vibe_dedup_key` as **write-once for each server's Vibe history**. Changing
it makes new keys unable to dedup with rows stored under the old key, and a
full push replaces only this machine's rows. A coordinated rotation requires
updating every machine and clearing or rebuilding the affected Vibe history on
the server; ccreport does not automate that. Identified records with a usable
dedup key push to a protocol 8 server and appear in its merged reports; update
the server before the client. Records missing either setting stay local, and
the push output names the missing setting. A file containing a model without a
verified price is withheld whole rather than offered for the server to reject;
no zero cost is stored. Mistral Large 4 and Mistral 5 Flash use their official
launch prices, including cached input.

A restricted or excluded Vibe record loses its project, cwd, repo, session and
thread fields, and its message ID becomes null. Every pushed Vibe `dk`, open or
redacted, is `vibe-hmac-v1:<namespace>:<HMAC-SHA256>`. The HMAC input is the
stored session ID and the journal action ID or hook collector line, beside a
version and importer namespace. Timestamp, model and token counts are not
inputs, so a copied call dedups even when its reported usage differs, while
distinct action IDs or lines with identical usage stay distinct. Machines with
the same `vibe_dedup_key` share keys across push tokens, salts and open or
redacted policies. The keyed pseudonym is stable and correlatable; it is not
anonymization. The file path is still sent as the server's per-file replacement
key, as it is for every source, and can identify a session file. Copying a hook
file preserves its line identities; independently collected files that assign
different lines to one call do not dedup. Archive, local `-A` pull and
request-speed ranges remain unsupported for Vibe. The status line, `ccu`, quota
guard and `limits` continue to use Claude Code data only.

See the [Mistral Vibe calculation notes](docs/calculation-reference.md#15-mistral-vibe-usage).

### Leaving a tool out

`sources` in `~/.config/ccreport/ccreport.toml` names the tools this machine
reads. Unset, it is all four; Claude Code is always on whether it is listed or
not:

```toml
sources = ["claude"]            # no Codex, no OpenCode, no Mistral Vibe
```

A tool left out is not looked for, so its logs are not parsed, and every report
and push leaves out what the cache already has for it. Those rows are hidden
rather than deleted, so putting the name back brings the history back,
including sessions whose logs have since rotated away. A file the server
already has stays there; set `CCREPORT_SERVER_SOURCES` on the server to leave
it out of the merged reports too. If `allow`, `exclude` or the restriction
changed while a tool was off, run `ccreport server push --full` after putting it
back: its files missed the re-push that change triggered, and the server keeps
the names it had.

## ccu

The quota dashboard, the same numbers as Claude Code's `/usage` screen, from
the same endpoint, cached for up to ten minutes:

```bash
ccu             # session, week, per-model and Extra quotas
ccu --force     # bypass the 10-minute cache
ccu --json      # the raw API body, unrendered; always a live fetch, never cached
```

The week gets a pace line comparing usage against elapsed time.
`CLAUDE_CODE_PACE_DAYS` sets the day the quota is meant to be gone by, counting
from whichever weekday the window starts on. It defaults to 7, and both this
and the status line's pace segment answer to it.

## The dashboard

![the merged spend dashboard: per-account totals, a daily cost chart, token tiles and a per-model breakdown](assets/dashboard.png)

One machine runs a server and every machine pushes its records to it, so the
dashboard reports spend across all of them. The server prices each record with
its own copy of the pricing table rather than trusting what arrived.

```bash
just serve      # http://127.0.0.1:8787
```

`CCREPORT_SERVER_DB`, `_HOST`, `_PORT`, `_NETWORKS` and `_MAX_BODY` configure
it; there is no config file. `_NETWORKS` defaults to loopback and gates the web
UI alone — a machine pushes from wherever it happens to be, and its token is
what admits it.

Mint a token under `/settings/machines`. That page shows it once, inside the
command that consumes it:

```bash
ccreport server connect http://host:8787 --token TOKEN
ccreport server status                      # what each server knows this machine as
ccreport server push                        # the status line also pushes on its own interval
ccreport --server http://host:8787          # the merged reports, in the terminal
```

The token and the push policy are written to `~/.config/ccreport/push.toml` at mode
0600. `--opt-in-repos work,ccreport` restricts that policy to the named
projects: every other project still sends its counts, but its name, session,
cwd and repo are stripped before the push and report as one aggregated row per
account. `--exclude-repos intranet` is the other direction, and needs no
restriction: those projects are stripped into the same aggregated row while
every other project keeps its name. `ccreport server allow` and `deny` edit the
first list afterwards, `exclude` and `unexclude` the second.
`--interval-minutes 5` sets how often the status line's detached push
runs; the default is 30. A metered link wants a longer interval, a wired desktop
a shorter one.

### The published image

A `vX.Y.Z` tag is what builds `ghcr.io/oroddlokken/ccreport:X.Y.Z` and
`:latest`, for `linux/amd64`. The image runs one worker and no reloader:

```bash
docker run -p 8787:8787 -v "$PWD/data":/data \
  -e CCREPORT_SERVER_DB=/data/server.db \
  -e CCREPORT_SERVER_NETWORKS='127.0.0.1/32 192.168.0.0/16' \
  ghcr.io/oroddlokken/ccreport:latest
```

`_NETWORKS` has to name the range a browser arrives from. Inside docker that
is the bridge gateway rather than loopback, so the default answers every page
403.

`CCREPORT_SERVER_SOURCES=claude` (comma- or space-separated, Claude Code always
included) is the server's half of `sources`. Ingest skips a whole file when
any of its records belongs to another tool and acknowledges the policy skip, so
a client that still sends one does not retry it forever. The rows an earlier
push stored stay in the database and drop out of every page and report until
the name is put back. After re-enabling a source, run
`ccreport server push --full` to offer files acknowledged while it was disabled.
Identified Mistral Vibe records follow the same switch once the server speaks
protocol 8; records without `vibe_account_uuid` or a usable `vibe_dedup_key` are
never sent.

## Install from a checkout

```bash
git clone git@github.com:oroddlokken/ccreport.git && cd ccreport
uv sync
```

Then put `bin/` on `PATH`, or install the CLI on its own:

```bash
uv tool install .
```

Every wrapper in `bin/` runs the modules out of the checkout rather than an
installed copy, so an edit takes effect on the next invocation.

## Updates

Homebrew is the update route the tools can name, so it is the one they report
on:

```
brew upgrade oroddlokken/tap/ccreport
```

The status line says when that is worth running, on a line under the cost
windows:

```
↑ ccreport v0.2.0 is available, run 'brew upgrade oroddlokken/tap/ccreport' to update
```

Twice a day a detached process asks GitHub's API for the newest release tag and
compares it against the installed version. The request never happens on the
render path. Set `CLAUDE_STATUSLINE_UPDATE=0` to turn the line and the request
off.

A checkout, a `uv tool install` and a bare wheel each update by a route this
cannot name, so none of them checks at all — a checkout pulls, and the other two
are reinstalled by whoever put them there.

The line is gone as soon as you upgrade, rather than waiting for the next
check: the stored tag is tied to the version it was compared against.

## Where the data is stored

| Path | What |
|---|---|
| `~/.local/share/ccreport/cache.db` | Parsed records, costs, usage row, rate-limit samples |
| `~/.local/share/ccreport/snapshots/` | One daily copy of the above, 14 kept |
| `~/.local/share/ccreport/vibe-hook/` | Opt-in Mistral Vibe hook events and collector diagnostics |
| `~/.vibe/logs/session/unified/` | Retained Mistral Vibe journal history, read-only |
| `~/.config/ccreport/ccreport.toml` | Optional `repo_roots` and `sources` |
| `~/.config/ccreport/vibe.toml` | Optional `vibe_account_uuid` and the shared secret `vibe_dedup_key` |

Not `~/.cache`, despite the file's name: the archive, the account log, the
rate-limit samples and the push watermarks are not rebuildable from the session
logs, and a cleanup sweep over `~/.cache` would take them. `XDG_DATA_HOME`
overrides the ccreport paths, `VIBE_HOME` the Vibe journal root, and
`XDG_CONFIG_HOME` the config path.

## Development

`just --list` prints every recipe. `just test` runs the suite, `just lint-all`
runs ruff, ty and pyright, `just fmt` applies ruff's autofixes but deliberately not
`ruff format`; see `AGENTS.md` for why.

Detailed calculations, cache schema and the reasoning behind the cost windows:
`docs/calculation-reference.md`.
