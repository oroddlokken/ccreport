# Agent Instructions

## Issue tracking

**dcat** is the issue tracker. Run `dcat prime --opinionated` at session start
and again after a compaction or a `/clear` — it prints the workflow rules and
the command reference, and is safe to run repeatedly. Then `dcat list` for the
backlog. Reserve `dcat list --agent-only` for autonomous runs with no human
present: it hides `--manual` issues, and `--manual` means human-in-the-loop,
not agent-skips.

Work in this order: (1) high-priority bugs, (2) high-priority features,
(3) standard bugs, (4) standard features. Ask the user which comes first when
two issues are in the same tier.

Make separate parallel Bash tool calls for multiple `dcat` commands instead of
chaining them with `&&` and `echo` separators.

Mark an issue `in_progress` when you begin it and `in_review` when its work is
done, one issue at a time, so the status reflects what you are working on right
now. Working on several related issues at once is fine as long as each is
marked as you reach it.

When the user reports a bug or asks for a change, ask whether to create an
issue before you write code. Set labels with `--labels` (`cli`, `api`, `docs`,
`testing`, `refactor`, `ux`, `performance`). `--labels` takes one comma- or
space-separated value and a second `--labels` flag overwrites the first
with no message — pass them all in one flag and confirm with
`dcat show`.

When research produces findings for an existing issue, ask as two separate
questions in order: "Should I update issue [id] with these findings?" and then
"Should I start working on the implementation?" — the user may want the issue
updated without starting work.

Wait for explicit user approval before closing an issue. When the work is done:
run `dcat update <id> --status in_review`, ask the user to test, ask "Can I
close issue [id] '[title]'?", and run `dcat close <id>` after they confirm. Then
ask "Should I add this to CHANGELOG.md?" — see Changelog below.


## What is here

Two tools over one SQLite database at `~/.local/share/ccreport/cache.db`
(`$XDG_DATA_HOME/ccreport/cache.db`), beside the snapshots and the server's own
file — not in `~/.cache`, because `ccreport_archive`, `account_events`, the two
snapshot series, the merge rules and `push_state` outlive the JSONL logs and
nothing rebuilds them:

- `src/ccreport/ccreport.py` — the CLI. Reads Claude Code's JSONL session logs,
  prices them, and reports by day, month, project, session and account.
- `src/ccreport/statusline.py` — the status line Claude Code runs on every
  render. Reads the same cache and spawns `usage_api.py` detached to refresh it.
- `src/ccreport/ccu.py` — the quota dashboard. Runs `usage_api` as a subprocess
  and draws bars, reset countdowns and a weekly pace line from what it printed.
- `src/ccreport/quota_guard.py` — the verdict the `UserPromptSubmit` and
  `PreToolUse` hooks in `bin/quota-guard.sh` share. Stops a session over
  `CCQUOTA_STOP` and warns over `CCQUOTA_WARN`, or over the per-window pair in
  `WINDOW_ENV` where the 5-hour or weekly window has one of its own.

`src/ccreport/server/` is the merged database the machines push to: a FastAPI
app over its own SQLite file, run by Granian (`just serve`), configured by
`CCREPORT_SERVER_*` environment variables alone. `ingest.py` is the write side,
`pages.py` the server-rendered UI that mints the tokens it checks, and
`report_api.py` the merged reports `ccreport --server URL` renders.
`dashboard.py` is the merged spend page it serves at `/`.
`src/ccreport/push.py` is the other end: it sends this machine's records, run
by `ccreport server push` (or its older spelling `ccreport push`) or by a
detached spawn from the status line.

`windows.py` is the rate-limit window: one instance's peak, fill span and burn
rate, the `SpendIndex` that prices a span and counts its cache reads, and the
`WindowSpend` those produce. It imports no rich and no cache_db, because
`ccreport limits` renders these as tables and `server/limits.py` renders the
merged ones as pages — and because cache_db reads `rl_window_key` from it, so
the identity a sample is stored under and the identity a report groups on stay
one rule.

`forecast.py` projects spend to a ceiling. It is pure and stdlib-light, because
`ccu` and the status line read it.

`speed.py` derives a request's span from log timestamps — the user line it
answered to its last block — for `ccreport speed`. It imports nothing from
ccreport, because scan.py stamps the span at parse time and the status line
reads the same derivation. The span and the turns are pushed (protocol 3), and
`server/speed.py` folds them through the same `SpeedBucket` for `/speed`.
Vibe's spans are null and `server/reports.load_speed` excludes its records;
request-speed support for Vibe is out of scope.

`wrapped.py` has the numbers behind `ccreport wrapped`: the range, the
streaks, the plan value and the persona. It renders nothing and imports no rich;
the cards are `ccreport.report_wrapped`.

`scan.py` reads the JSONL logs into `ccreport_files`, `ccreport_records` and
`ccreport_turns` and is the only writer of any of them. It imports no rich, because the push refreshes
that cache before it sends and the CLI is not always what runs first.

`pricing.py`, `cache_db.py`, `exchange.py`, `aggregate.py`,
`project_identity.py` and `usage_api.py` are shared. `update_check.py` is
spawned by the status line alone. `bin/` has the wrappers that Claude Code's
settings.json and a PATH entry point at. Four of them are force-included into
the wheel at `ccreport/scripts/`, since settings.json names a path and a wheel
install has no checkout to name; `ccreport scripts` prints where they are,
and `ccreport.SHIPPED_SCRIPTS` is the other half of that pyproject list.

The status line renders on every frame, which is why it imports nothing outside
the stdlib and defers `cache_db` (and with it sqlite3) into the functions that
touch the database. A new top-level import there costs every render.

Detailed calculations: `docs/calculation-reference.md`. Read on demand.

## Pipeline rules

- S/W rate limits come from Claude Code on stdin (`rate_limits.five_hour`,
  `.seven_day`), never from a fetch. The usage API is called only for what it
  alone supplies — Sonnet %, the scoped per-model limit, Extra spend — per
  `_api_fetch_needed`; otherwise the spawn is `--costs-only`
- The usage row is one global singleton; the cost summary is keyed by project. A
  fresh row therefore does not mean a fresh summary, and `_fetch_usage` spawns
  `--costs-only` on the fresh-row path too once this project's summary has aged
  out — otherwise one project's session keeps every other project's from
  refreshing. That gate is `cache_db.is_costs_refresh_blocked()`, never
  `is_fetch_blocked()`: the costs lock skips the API error backoff on purpose
- No render derives the `*_project_cost` split itself: that walks every JSONL
  file in the project on the frame Claude Code is waiting on. A summary too old
  for the merge still supplies the split, up to
  `COST_SUMMARY_FALLBACK_MAX_AGE`, and past that the cost windows show the
  machine-wide total alone until the detached refresh is written. Only the project
  keys are taken from it — `_fetch_usage` never receives that read, since a hit
  would suppress the refresh spawn it gates on the fresh one
- Both refresh spawns pass the window bounds as `--session-reset`/`--week-reset`,
  native stdin readings first and the cached row only as fallback; `usage_api.py`
  in turn treats them as the fallback for a response that omitted `resets_at`.
  Without a bound `compute_costs` omits `session_window_cost` instead of zeroing
  it, so the row would keep the previous window's total across a rollover
- Renders within 15 s (`FAST_TTL_S`) reuse the previous render's fetch results —
  git, battery, dsp, dcat, usage row, cost summary, session cost and the model
  families that session logged, and the rendered sandbox, sessions, account and
  update segments, and the configured auto-compact window — from a per-session file
  (`_Fetched`, guarded by `_FAST_CACHE_SCHEMA`). Native S/W, clock, ctx% and
  countdowns stay live from stdin. The only bookkeeping the fast path keeps is
  cache-stats accumulation, keyed on `total_in` changing; account capture and
  rate-limit snapshots run on slow renders only
- A second per-session temp file (`.memo`, `_load_memo`/`_save_memo`) has what
  no later render need re-derive and so has no TTL: the DSP verdict, fixed once
  the session's `claude` was launched, and the `(path, mtime_ns, size)` of the
  config file that the last account capture parsed — the path is in the stamp
  because `statusline._config_json_path` picks the first of
  `~/.claude-config/.claude.json`, `~/.claude/.claude.json` and
  `~/.claude.json` that exists, and a file appearing in a config directory is a
  different file rather than a rewrite of the one the stamp came from
- The quota guard reads and never fetches. S and W come from the `.quota` file a
  slow render writes while `CCQUOTA_STOP` is set — `rate_limit_snapshots` stores
  a row only when a reading moves, so its newest ts dates the last change and
  cannot date the last observation — and Sonnet and scoped come from the usage
  row. Each source has its own budget, `NATIVE_MAX_AGE_S` against a render's
  cadence and `API_MAX_AGE_S` against `statusline.USAGE_HEARTBEAT_S`; past it the
  window is unknown and blocks, while a null column on a row inside the budget is
  the plan not having that quota and is not watched. A percent whose reset time
  the response omitted — a scoped window at 0% that has not started counting —
  is a reading and not an unknown, at the cost of the rolled-window zero check
  and of a warning that dedupes per session rather than per window instance.
  `read_windows` opens its own read-only connection rather than
  `cache_db.get_connection`, whose bootstrap and daily snapshot do not belong
  before every tool call
- The update line comes from `update_check.py`, spawned detached on slow renders
  when the stored stamp is older than `UPDATE_CHECK_INTERVAL_S` (36 h). The child
  writes that stamp on every outcome, failures included, so an unreachable API
  cannot become a spawn per render. It reports for a Homebrew install alone,
  matched on a `Cellar/ccreport` pair in the resolved package path: a checkout
  pulls and a `uv tool install` is reinstalled, so neither has an upgrade
  command this could name, and nothing updates itself — there is no
  `ccreport update`. The unit is the `vX.Y.Z` tag, which publishes a GitHub
  Release, a GHCR image and the tap's formula (`docs/releasing.md`), compared
  against `importlib.metadata.version`. A stored tag is rendered only while
  `update_local_version` still equals the installed version, so a
  `brew upgrade` silences the line instead of repeating a release the user has
  acted on
- A rate-limit sample is pushed like a record: `push.build_samples` resolves the
  account off `account_events` and sends everything newer than a per-server
  watermark (`cache_db.read_push_samples_at`), which `--full` and a policy
  change clear with the file one. Nothing is redacted — a sample has a
  window name, a percentage, a reset time and a model, none of which is a
  project or a session — so a restricted machine sends the rows an open one
  does. The server keys them on (machine, window, ts) and REPLACEs, so a
  re-offered sample is a no-op
- `ccreport server disconnect <url>` is the other end of `connect`. It removes
  the entry from push.toml through `push.remove_server` and clears every local
  row keyed on that URL through `cache_db.forget_server`: `push_state`, the
  per-server meta keys enumerated in `_PUSH_META_NAMES`, and both remote cost
  tables. Those last are the ones that matter — left behind, `-A` and the status
  line's merged windows go on adding a server nobody pushes to. It previews
  what will go and confirms first (`--yes` skips), because the token's plaintext
  is nowhere else and reconnecting needs one minted afresh. Nothing on the
  server is touched, and the server's line in the `.restricted` marker survives:
  disconnecting says nothing about what this machine may name, and taking the
  line out is how a later reconnect to the same server would read as open
- What the client and the server agree on over the wire is
  `protocol.PROTOCOL_VERSION`, one integer bumped by hand when the bytes change:
  a new payload section, a renamed or retyped field, a new accepted value for a
  wire field, a response key a client reads. Not the package version, which
  hatch-vcs reads off the newest `vX.Y.Z`
  tag and which moves with every release whether or not the bytes did, and not
  a commit sha, which differs on every commit and so can only ever be advisory.
  A refactor that moves no bytes needs no bump, and neither does a schema change
  the payload does not expose — the two `MIGRATION_CHAIN`s are the versions for
  those. `protocol.py` imports nothing, because `push.py` must stay clear of
  rich and `server/ingest.py` is on the other side of that line. Every ingest
  request includes it and every response returns it, `/health` included. A client
  *ahead* of the server is refused with 409 before the machine row is written
  and treats it as terminal the way it treats a 401 — a half-read payload
  answered 200 is the failure this exists to catch, so `post_batch` also refuses
  a reply whose `protocol` is below its own, which is the only thing that
  catches a server predating the field. Protocol 8 added Vibe's source value;
  a protocol-7 server validates that nested field before its protocol check and
  answers 422, so `post_batch` treats that specific refusal as terminal with an
  update instruction. A client *behind* pushes normally; that direction is a
  line in `ccreport server status`, never a refusal.
  `ccreport server connect` checks it at setup and writes no push.toml on a
  mismatch
- `ccreport server pull` and `server sync` bring back what the account's *other*
  machines spent, so the status line's cost windows and `ccreport -A` are the
  account's total rather than this machine's. The transport is the ingest
  response, not `/v1/report`: that endpoint is inside the network allowlist
  and would answer nothing when the laptop is away from home, which is when the
  other machine's spend is most missing. The exclusion is by dedup identity, not
  by machine id — `server/pull.py` drops the asking machine's rows and then any
  remaining record whose dedup key that machine also pushed, because the server
  dedups across the set it folds and a client adding its local total to that
  set's leftovers cannot see the overlap. Two grains, since neither derives the
  other: per-minute cost buckets bounded to the longest `pricing.ROLLING_WINDOWS`
  span, which the client sums into windows so that list stays out of the
  protocol, and one row per (machine, day, project, model) which keeps every day.
  A client before protocol 7 gets those rows without the model
  (`pull.without_model`), because it fails its whole push on a model name.
  `remote_window_costs` and `remote_day_costs` are their own tables and are
  never mixed into the corpus — `scan.py` stays the only writer of
  `ccreport_records`, and a per-machine row is what makes the staleness marker
  per contributor possible. Both are scoped to `read_latest_account()` on the
  read side as well as the write side, so a login switch cannot add a previous
  account's spend to this one's windows; those rows stay rather than being
  deleted, and the read filter is what makes that safe. `ccreport` never opens a
  socket, `-A` included: only `server push`, `server pull`, `server sync` and
  the status line's detached spawn talk to a server. The spawn is the existing
  `python -m ccreport.push`, whose `run_once` pulls by default — one round trip
  rather than the separate `pull_next_at` gate the epic first sketched. The
  session table is the one `-A` cannot merge and says so; `--json` is this
  machine's records whatever `-A` says, since an entry there is one API call.
  `model -A --json` is the exception: it adds the pulled rows, and every
  entry there has `pulled` and its number of `calls`
- The Extra column is the only real money in a window report; everything else
  there is an API-price valuation. Its series is `extra_usage_snapshots`,
  cumulative dollars within a billing month, written by slow status-line renders
  and pruned to 31 days by `cache_db.write_usage_cache`. `push.build_extra`
  sends it behind its own watermark (`read_push_extra_at`, cleared by `--full`
  and a policy change with the other two) into the server's
  `extra_usage_samples`, which is never pruned — past 31 days the server's copy
  is the only one, the same answer `ccreport_archive` gives on the client. The
  reading is the *account's* cumulative spend, so two machines on one account
  report the same dollars rather than halves of them: `limits._instance_extra`
  answers a window from one machine's series alone, whichever has the most
  readings inside the span. Merging them would let a lagging reading come after
  a higher one, and a drop in this series is what `windows.ExtraIndex` reads as
  the billing month rolling over
- A quota belongs to an account, not to a machine, so `server/limits.py` groups
  samples on (account, window, model, reset) and two laptops signed into one
  account draw one fill curve. It prices each window per call, bounded to the
  window spans, because a 5-hour window is priced over hours and a grouped row
  has folded the hour away — and not at a coarser grain either: bucketing by
  (model, minute) moved a window's spend 9.7% and by five minutes 37%, since a
  fill span of minutes is most of one bucket. Per call is not per record,
  though. `reports.load_spend` reads the five columns `windows.SpendIndex`
  keeps — instant, USD, cache reads, observed input, family — and
  `SpendIndex.from_rows` takes them as they are, where building a UsageRecord
  each cost a week window 83,250 of them to sum three columns. What the page
  *plots* is folded, through `reports.load_bucketed`: `load_grouped`'s columns
  cut again at the axis the charts already sum into, `FLOOR` so a call before
  the origin cannot be counted in the first bucket, each group with its own
  earliest instant so a caller recomputing the position has nothing to round.
  36,846 records became 269 rows and no drawn number moved. `/limits` is
  registered before the `/{dimension}/{key}` catch-all, and one window's page
  has the model and the account in the query string: both can contain a slash
- The month and year breakdowns and the "Value vs plan" tile both price a span through
  `dashboard._Plans`, which reads the declared timeline once per render. The
  `SLICE_SCOPES` pages have the tile alone and no plan columns: a project's row
  beside the whole subscription read as a plan that lost money. The
  tile shows wherever a plan is declared; on the `SLICE_SCOPES` pages — model,
  project, machine — the numerator is one part of what the subscription bought
  and the denominator is all of it, so the subline says "this project alone".
  Without that qualifier the sentence reads identically on a page about one
  model and a page about everything. A scoped page prices the span its own
  records cover (`_active_span`) rather than the range bounds, which on the
  all-time toggle start at the server's oldest record; a period page is the
  exception and charges its whole period, because the month was paid for
  whether or not every day of it was worked. What it divides by is every
  declared plan, not the plans of the accounts the page happens to show: a
  subscription is paid for on a day that account was idle, the same reason a
  month page charges the whole month. An account page passes its own account
  and divides by that one alone, and a plan that stopped is a `[[tier]]` entry
  with no tier field, which prices to None and leaves the sum
- Which rows a report has is `aggregate.py`; what they look like is
  `ccreport.py`. The row builders there are the one place the rollup path and
  the full record path meet, and the server folds records through the same
  functions, so nothing in `aggregate.py` may import rich. `tests/golden/`
  has the pre-split rendering of every report — a diff there means the split
  changed output
- A schema change reaches a database that already exists only through
  `migrations.py`: a numbered `Step` appended to `MIGRATION_CHAIN` in
  `cache_db.py` or `server/db.py`, one version above the last. `SCHEMA_VERSION`
  is the chain head and is never hand-edited. The `CREATE ... IF NOT EXISTS`
  scripts still create a new table or index, and `Step(N, "name")` with no
  callable is what moves the version that re-runs them — but a column added to a
  table that is already there is skipped by the very `IF NOT EXISTS` that makes
  the script safe to re-run, so it needs a step that does the `ALTER`. An index
  over a column that arrives that way goes in the step too, not the script:
  `connect` runs the script first, and on a database written before the step the
  column is not there yet — `idx_srec_group` is the one, and the script says so
  where it used to be. Steps run
  inside a transaction with the stamp, so one may not `BEGIN`, `COMMIT` or turn
  `foreign_keys` off, and needs no meta flag: its version is the flag. Correct
  a step that has shipped with a new step: an edit of the old one does nothing in
  a database that has applied it, and `migrations.run` does not report it. The five
  meta-flagged repairs in `cache_db._run_migrations` and `_ADDED_COLUMNS` are the
  frozen pre-baseline bootstrap at 11, and nothing renumbers them
- The server prices every record at ingest with its own `pricing.py` and stores
  the client's cost, if the log had one, in a separate column. A model it
  has no price for fails that whole file with a reason in the response — never
  a stored zero, which is a week of money that looks like an idle week. Only
  the `<...>` pseudo-models cost a known zero
- The client checks a Vibe record's price before it offers the file.
  `push.build_files` leaves out the whole file when any record has no verified
  price, counts those records and names their models in the push output, and
  leaves the watermark unmoved. The server check above remains the boundary for
  direct ingest and older clients
- The server refuses forms sent from other sites. `middleware.OwnFormsOnly` is
  around the whole app, so a new route needs nothing. A route that a program posts
  to checks a token and goes in its `exempt` set in `factory.py`
- Ingest is outside the web UI's network allowlist and the UI is inside it,
  wired in `factory.py`: a machine pushes from wherever it is and its token is
  what admits it, while the pages are reachable from home and nowhere else.
  `/static` is behind the gate with the pages it styles, through
  `middleware.NetworkGated` rather than the dependency: `app.mount` takes no
  `dependencies`, so the check has to be one layer down in the ASGI app
- The dashboard is `/`; everything that administers the server is under
  `/settings` — machines, minting and account names, forms and redirects
  included. `/tokens/{hash}/revoke` and `/delete` are the exception: they
  redirect through Referer and are posted to from whichever page listed the
  token
- `/{dimension}/{key}` is one entity's page, for each of `dashboard.SCOPES`. It
  is registered last in `pages.py` and matches whatever the named routes did
  not, which is why `factory.py` mounts `/static` before the router — the
  catch-all would otherwise answer 404 for every asset. The scope matches the
  string the breakdown table shows, not a stored column, so an alias, a machine
  label and a redacted project bucket each reach their own rows. It is cached
  through `dashboard.cached_detail`, which invalidates on the `content_stamp`
  and local date `cached_build` does but evicts: the index has one entry per
  range toggle, where an entity page has one per model, project, machine,
  account, day, week, month and year, and a new day arrives every day
- `GET /settings` is the one page under that prefix that stores nothing on the
  server: a cookie (`pages.HIDE_REDACTED_COOKIE`) says whether this browser
  wants redacted spend left out, because which spend a person wants drawn is a
  property of their screen and there is no login to hang it off. What it drops
  is `reports.MergedRecord.redacted`, the record's own NULL project column
  rather than a match on the bucket name, which a project called
  `foo-aggregated` would answer to as well, and `dashboard.build` drops those
  records at the load so the fold, the axis and every breakdown see one set.
  `hide_redacted` is in both view cache keys, or one browser's cookie answers
  another's request. `/limits` and the `/settings/*` lists count them either
  way — a window is priced from `load_spend`, which stops at five columns and
  has no project, and hiding a bucket from the page that names its account
  is how you lose the way back
- A drag across the dashboard's Daily chart loads `/?from=…&to=…`, both days
  included, and the server folds the whole page for them. `dashboard.chosen_span`
  is the one parser: a pair it cannot use is no selection, and it cuts the span
  to the days that can have records, because the axis has a column per day.
  `days` stays in the URL as the range that "Clear selection" goes back to, and
  the links to entity pages pass the span on. A period page ignores it. These
  views are in the bounded `_DETAIL_CACHE`, not in the index's
- The same from/to come from a sideways finger drag (`selectByTouch` in
  dashboard.js, since uPlot listens to the mouse alone) and from the two date
  fields, which are what a keyboard and a page without scripting have
- A rate-limit window is split in two where its quota started again under one
  reset time: a fall a declared plan change explains, or an early reset, which is
  a fall that the readings after it confirm: one more low one after 0%, or a climb
  in small steps from higher up (`windows._reset_early`). An idle session's old
  reading falls as far but jumps back. The status line's pace,
  `ccu`'s and the week cost start there too, through `pricing.quota_rebase_epoch`,
  which asks only the samples of the running window: a rollover is a fall to 0%
- "Tokens by kind" is the one chart that does not start at zero. It has a log
  scale, because cache reads are about fifty times the other kinds
- Amounts are English on every server page and in every browser, as the CLI
  prints them; only dates follow the browser. Nothing in JS may format an amount
  with `CCREPORT_LOCALE`
- A name nothing stored answers to is a 404 with a page of its own.
  `dashboard.is_known` reads the whole history to say so, and only for a page
  that came out empty: a name that is idle in the range, hidden by the
  redacted-spend cookie, or a machine that has not pushed yet is a real one
- The tiles on `/limits` are the windows that have not reset, whatever the range
  toggle says. `LimitsView.running_at` drops one whose reset has passed since the
  view was built, because the cache keeps a view until a push or midnight. "Last
  change" is not "last seen": a reading is stored only when it moves
- A month or year *row* is priced for the days the page covers of it, up to
  today, and says "5 of 30 days" where that is not all of them
  (`dashboard._price_rows`): five days of spend against a whole month's plan
  reads as a month that barely paid for itself. The Value vs plan *tile* on a
  period page still charges the whole period, and a running year only to the end
  of the current month (`_billed_until`), because the months after it are not
  billed yet. So a running period's page and its row differ on purpose
- Kroner saved is the kroner total minus the plan in kroner, each month of the
  plan at that month's last rate (`_Plans.cost_nok`). Converting the dollar
  difference at one date made the saving larger than the total it came out of
- An account's chart colour is `dashboard._account_slots`: its position among
  every account the server has, oldest first, and never its rank on the page. The
  slot is sent with each series and account trace. Models, kinds and machines
  take the palette in trace order, and "Other" is grey (`Trace.folded`)
- Rows of a period breakdown are newest first and every other breakdown's are by
  cost. On a detail page a breakdown with one row is a link under the total and
  not a table, and so are the rows an idle period has only as links
- A period page's header has `dashboard.period_links`: previous and next. The
  wider periods are under the total with the other single rows. Links out of a period page to anything that is not a period pass
  its days on as from/to, and one day of an entity charts by hour
- The four `dashboard.PERIODS` — day, week, month, year — are their own range and
  print no toggle: the span is the page. A day charts by hour, so it is the one
  build that calls `reports.load`; a week and a month chart by day and take
  `load_grouped`, which folds the hour away. All four widen the ts window by a
  day at each end and match `day_key()` afterwards, because `day` is the
  machine's calendar day and a machine on another clock keeps records whose
  instant falls outside this server's day. `period_span` counts the axis over
  `date` arithmetic rather than `(end - start).days`, which is one short in a
  month that changed clocks. A week is keyed on any date in it and opens on
  that date's Monday, so its seven URLs draw one page, and a key the period
  cannot parse is a 404 rather than an empty page that reads as an idle month
- A detail page draws four charts rather than one with a toggle, and each has
  one scale: cost by account, cost by model, tokens by kind and calls do not
  share an axis. A cost chart whose split leaves one trace is dropped — an
  account page's cost by account, and a project one account worked on — so a
  page draws at most four and never redraws its headline figure under a second
  title. Series colours come from `static/palette.js` in fixed order, so a
  filter that drops one series never repaints the others, and the six hues are
  validated as a set against the dark surface — re-run the dataviz validator
  before changing a value. A seventh series folds into `Other` at
  `dashboard.TRACE_LIMIT`
- A stylesheet or script is linked through the `asset()` template global, never
  as a bare `/static/…` path. It stamps the URL with the file's mtime, because
  StaticFiles sends no Cache-Control and a browser is otherwise free to use
  yesterday's app.css against a page you just changed
- The client resolves before it sends: a Claude account from `account_events`
  (`accounts.py`, shared with the CLI so a detached push needs no rich), another
  tool's stored `account_uuid`, or Vibe's explicit top-level `vibe_account_uuid`
  in `vibe.toml` (`sources._vibe_string_setting` reads `ccreport.toml` only for a
  setting that file does not have); and the project name through this machine's own override
  rules. The server has no merge rules and treats the pushed name as final. Each
  record also has the machine's UTC offset at that instant, which is what makes
  `server_records.day` the machine's calendar day rather than the server's. A
  row no identity covers is left here rather than sent under a placeholder,
  which grouped on the server as an account of its own with real spend.
  `push._attribution` answers Claude records and `push._payload_record` applies
  the external identities. `ccreport adopt` claims older Claude history only.
  `sources.vibe_account_uuid()` is the user's attestation that one stable
  Mistral account ID paid for all retained Vibe history on this machine; local
  `_keep` and push apply it at read time, so existing and orphaned cache rows
  need no migration, and the rollup fingerprint includes it. After changing the
  declaration, a `--full` push offers files whose watermark already moved. A
  file with any record or turn no identity covers is not offered at all, since the
  server replaces what it has per (machine, path) and a partial or emptied file
  could erase rows it may be the only copy of; no partial watermark moves. Once
  the claim exists, the next push offers the whole file, or `--full` recovers a
  file an earlier push acknowledged only in part. `PushResult.unattributed_turns`
  counts turns omitted for want of an account, and the CLI prints the adoption
  hint also when only turns were left out
- `~/.config/ccreport/push.toml` is the machine's whole push policy — server,
  token, `restricted`, `allow`, `exclude`, `salt`, `networks`,
  `interval_minutes` — written by
  `ccreport server connect` at mode 0600, one `[server."URL"]` table each.
  There are no environment variables for any of it. The mint page types the
  networks and both project lists into the connect command it prints and stores
  neither: the server never stores a machine's policy, only the line that sets
  it. A `.restricted` marker
  is beside it, one URL per line, and for a server it names it takes precedence: an entry
  that lost its `restricted = true` to an edit or an old backup redacts
  everything rather than reading as open. It is scoped per server because the
  restriction is — one machine pushes redacted to a work server and named to
  its own — and a marker with no URLs is the whole-machine claim written before
  the scope existed, which still restricts every entry. `push._write_marker` is
  the one place that claim is narrowed, to the URLs push.toml declares
  `restricted = true` for, and only under a `connect` or an `allow` someone
  typed
- The marker guards `exclude` the same way, as `exclude <url> <project>` lines
  under the same prose, and `load_config` takes the union of those and the
  entry's own list. Only a write with an `exclude` key narrows them, which
  is `ccreport server unexclude` and a `connect` that names the flag — a
  `connect` about the networks says nothing about which projects are hidden and
  must not drop one. A marker with exclusion lines and no bare URL claims no
  restriction: nothing predating the per-server scope could have written one,
  so unlike a file with no lines at all it is a marker that names what it
  claims. The name runs to the end of the line, so one with a space survives
- A restricted machine sends every record's counts and strips the identity of
  any project outside `allow`: project, session, cwd and repo all become null,
  and an external record's `thread_id` goes with them. Vibe's `mid` also names
  its session, so redaction nulls it. Every pushed Vibe `dk`, open or redacted,
  comes from `push._vibe_dedup`: HMAC-SHA256 under the dedicated shared
  `vibe_dedup_key`, over a version, importer namespace, stored session ID and
  the journal action ID or hook collector line. Timestamp, model and token
  counts are not inputs, so copied calls with different usage dedup while
  distinct IDs with identical usage stay distinct. Machines must share that key;
  push tokens and salts do not affect it. The pseudonym is stable and
  correlatable, not anonymization. A missing key or unusable stored identity
  leaves the record local rather than sending `dk=None`. Independently collected
  hook files with different line assignments do not dedup. The file path remains
  the server's per-file replacement key and can identify a session file;
  redaction applies to record fields. `exclude` is the other
  direction and needs no restriction: the projects it names lose
  the same identity fields however open the server is, so a machine can name every
  project but the two it cannot show. The two lists compose rather
  than order each other — a project in both is stripped, or `exclude` would
  mean nothing on the server it is most needed on — and an excluded project
  goes into the same per-account bucket a restricted one does.
  A pseudonym per project would have drawn a row each, and the count of private
  projects with a price on each is the shape of the work. `reports.project_display`
  folds every null project into one bucket per account instead —
  `<alias>-aggregated`, or `<account label>/aggregated` where nothing is named,
  or `<uuid>/aggregated` where the record had no label. The alias replaces
  the whole account segment, slash included. `push.pseudonym` and
  `pseudo_session` are kept with no caller, as is `salt`, so re-introducing a
  grouping key needs no config migration
- Changing `restricted`, `allow`, `exclude`, `salt`, the local merge rules or
  `push.REDACTION_SHAPE` moves `policy_hash`, which clears the watermark *and*
  sets `replace` on every file — the server's skip is keyed on (mtime_ns, size),
  and the logs that had the old names are closed and will never change
  again. REDACTION_SHAPE is what a change to `redact` has to move when it
  changes bytes a server already accepted. Vibe's keyed dedup shape needed no
  bump: protocol 7 rejected every Vibe record, so no stored bytes used the old
  shape. `vibe_account_uuid` and `vibe_dedup_key` are not in `policy_hash`.
  Changing the account declaration needs the documented `--full` push. A file
  with any record or turn lacking an identity or usable key is not offered at all,
  so setting a previously missing key leaves the whole file pending rather than
  moving a partial watermark. `push_to` captures both Vibe settings before
  payload construction and redaction, and keeps the replacement stamp while any
  pending file was rejected, not offered or skipped as an unchanged fingerprint,
  so their next offer cannot read as unchanged. A source-policy skip has a
  detail and is acknowledged instead, so a disabled source is not resent forever.
  It refuses an invalid Vibe wire key after redaction
  before transport. The dedup key is write-once for a server's Vibe history:
  changing it needs a coordinated update of every machine and a clear or rebuild
  of the affected server rows, not merely a full push from one machine. Removing
  either declaration leaves the server's rows in place because no partial or
  emptied file is offered. How wide the
  re-push is, is
  `push.repush_scope`. A digest cannot say which of
  its six inputs moved, so both project lists are stored beside it and
  substituting them back into the hash is what tells them from the rest:
  reproduce the stored digest and the lists were the only difference, and then
  the files whose records *resolve* to a project that entered or left either
  are the only ones whose bytes change — the resolved name, because a merge
  rule can point a record at a project it was never logged under and that is
  the name both lists are matched against. Both are substituted at once, or a
  project moved from `allow` to `exclude` reproduces neither digest and reads
  as the whole corpus. Anything else — restricted, the salt, REDACTION_SHAPE,
  the merge rules — re-points every record and is still the whole corpus, as is
  a server with no `allow` recorded yet. An unrecorded `exclude` beside a
  recorded `allow` is not that case: the key arrived after the watermark did,
  and before it every server excluded nothing, so it reads as the empty list.
  An empty `exclude` is also left out of the digest material entirely, which is
  what kept the key's arrival from charging every configured machine a corpus
  it had already pushed. `clear_push_state_for` is the narrow clear that goes
  with the narrow offer, and `ccreport server exclude` leaves the watermark to
  it rather than clearing the lot the way `allow` does
- A wide re-push is many requests, which is why `push_state` moves after each
  batch rather than after the loop and the new policy is stored before the
  first one goes out. The clear and the `replace` stamping are separate for
  that reason: `read_push_replacing` keeps the stamp after a run that died
  partway, or in which a file was rejected, not offered or skipped as an unchanged
  fingerprint, where clearing again would throw away the batches the server already stored, and dropping
  the stamp would offer the rest as an ordinary push that the server's
  (mtime_ns, size) skip then ignores
- What the server calls an account is `reports.account_display`: the
  `account_aliases` row, then `server_records.account_label`, then the uuid. The
  /settings/accounts page writes it and `server_records` is never rewritten, so
  the login email stays in the history and leaves the screen. `db.content_stamp` reads
  that table for the same reason it reads `ingest_files` — a rename has no push
  behind it and the dashboard's cache would otherwise keep drawing the email.
  An alias also filters: `db.accounts_with_alias` widens the account clause so a
  name typed off the dashboard selects what the email does
- What it calls a machine is `machines.label`, typed on the /settings/machines
  page and never touched by a push. `db.set_machine_label` stamps
  `label_updated_at` for the same reason an alias stamps `updated_at`, and
  `content_stamp` reads it; a blank field stores the machine_id rather than an
  empty label, which every reader would draw as a machine with no name
- What it calls a project is `project_aliases`, keyed on (machine_id, project)
  and typed on the /settings/projects page: two machines that checked one repo
  out under different names are one row once both pairs have the same alias,
  and a name is only unique within the machine that pushed it, so the key
  cannot be the name alone. `reports.project_display` reads it,
  `db.projects_with_alias` widens the project clause in `_clauses` *and* in
  `_dedup_clause`, and `content_stamp` reads both its count and its max. The
  pair is sent in form fields rather than the path — a project name contains
  slashes. A NULL project has no row here: it is a restricted machine's
  redacted bucket, named off the account
- Revoking a token stamps `revoked_at`; deleting it removes the row. Both stop
  the next push, and which one to reach for is whether the machine is still out
  there. `POST /settings/machines/{id}/delete` takes the machine, its tokens,
  its `ingest_files` and every record it pushed, through the ON DELETE CASCADE
  those three declare — behind the machine id typed into a form field, because
  this server is the only copy of those records once the machine's logs have
  rotated
- The network gate is `on_allowed_network`: a connected UDP socket per CIDR,
  which picks a route without sending a packet, so a VPN handing out an address
  in range counts as being on the network. Every CIDR is parsed before any is
  probed, since a machine that matched the first one would otherwise never
  reach the typo in the second. A blocked push writes no watermark and still
  stamps the attempt
- `push.run_once` calls `scan.refresh_cache()` once a server has cleared every
  gate — after the interval, the terminal state and the network check, so a run
  that sends nothing parses nothing. It sends what `ccreport_files` has and
  only a parse writes that table, so without this a machine whose reports
  nobody opens offered the corpus as it stood when someone last typed
  `ccreport` while every attempt stamped a success
- The push watermark is `push_state` in cache.db, written from the server's
  response and never from having sent it, so a rejected file is retried. The
  status line spawns `ccreport.push` but never imports it: its gate is one meta
  key, `push_next_at`, that the child writes on every outcome. How far the
  interval widens after a failure and which servers are due are in `push.py`,
  and a 401 is terminal — a revoked token stops the machine rather than
  retrying every interval. The widening is `push.attempt_interval()` alone:
  `due()` and `next_attempt_at()` both call it, so a per-server
  `interval_minutes` doubles from its own base and `MAX_INTERVAL_S` never
  shortens a base set above it
- The attempt stamp moves on every outcome, so it cannot date a push. What
  `ccreport server status` prints as `last push` is the separate `success`
  stamp `write_push_attempt(succeeded=True)` writes on the success path alone,
  and a failed attempt renders as itself with the `reason` stored beside it —
  a count of failures cannot tell connection-refused from a 500
- The dashboard folds grouped rows, never records: `reports.load_grouped` asks
  SQL for one row per (machine, account, project, model, day) and returns a
  `UsageRecord` per group with its summed tokens, its summed cost and its
  call count in `count` — the rollup trick the CLI plays, through the same
  `aggregate.py`. Half a million calls reach Python as a few thousand groups.
  The dedup repeats every filter but the date bounds: which copy of a synced
  call survives depends on the set being deduped, and no ts bound can split a
  pair. `dashboard.cached_build` then keeps one view per range toggle against
  `db.content_stamp` and the render's local date, so a page is rebuilt when a
  push moved the records or the day rolled over, and not per request
- Anything that sums or counts `server_records` goes through
  `reports._dedup_clause`, and is in `reports.py` for that reason —
  `account_overview` and `project_overview` are there rather than in `db.py`,
  which has no total of its own. Two machines that share session logs push
  the same call twice, and so does one machine whose synced home directory
  wrote a call to two logs, so a raw `SUM` is not a smaller answer than the
  deduped one but a different number: /settings/accounts drew 2.2x the
  dashboard and /settings/projects 2.16x the project page until each was moved.
  The dedup's trade comes with it — the lowest id per (account, dedup key)
  is kept, so a call two machines pushed counts for the machine whose copy was
  kept and not for the other. The one count left raw is `db.machine_overview`'s,
  which is what a machine pushed and what deleting it takes away — the column
  says `Pushed`
- Which copy that is, is `server_records.dup`, decided when the row is written
  rather than per query: 1 on every row that is not the lowest id within its
  (account_uuid, dk), 0 on the lowest id and on every row the log gave no key.
  Half the table is dup=1, and rediscovering which half cost a materialized
  384,063-row subquery on every request — the flag took the dashboard fold from
  1.69s to 0.20s and /settings/accounts from 2.16s to 0.23s. `db.py` is the only
  writer: `_reconcile_dup` over the keys one file touched, `reconcile_all_dup`
  where the keys are too many to name, which is the migration and a machine
  deletion. Both directions matter — an inserted copy is a duplicate because
  SQLite hands out ids above every surviving one, and deleting the kept copy
  promotes whichever copy is next, which is why `replace_file_records` reads the
  file's keys before it deletes them. `_dedup_clause` reads the flag wherever
  the filters cannot move the answer, which `reports._narrows_dedup` decides:
  account and the date bounds cannot, project and machine can, and there the
  subquery still runs. The invariant the two forms share is a test, because
  nothing at runtime rechecks it
- The server's SQLite is opened with `db.MMAP_SIZE` and SQLite's own 2 MB page
  cache. The map is what a report's index reads use and is shared across
  worker threads, where a page cache is a copy per connection: 64 MB of cache on
  top of the map bought 0.08s on a host with 5 GB of memory. `ANALYZE` is
  refused, not merely absent — with statistics the planner drops the covering
  scan of `idx_srec_group` and the all-time dashboard goes from 0.17s to 2.14s.
  Nothing may add a `sqlite_stat1` table to this database. `db.truncate_wal`
  after an ingest is the other half: the automatic checkpoint copies pages back
  but never shortens the file, and long-lived reader connections keep it from
  resetting, so it reached 204 MB beside a 774 MB database with every page
  already checkpointed
- The dashboard's chart library is vendored under
  `server/static/vendor/`, not fetched from a CDN, so the page draws with no
  internet. Nothing updates it: a new version is a deliberate copy plus an edit
  to that directory's README, and `tests/test_dashboard.py` fails if any
  template or asset grows a remote origin
- Which tools are read is `sources.enabled_sources()` on the client (`sources`
  in ccreport.toml) and `server/config.enabled_sources()` on the server
  (`CCREPORT_SERVER_SOURCES`); Claude is always in both. A tool switched off is
  hidden, never deleted: `scan.discover_jsonl_files` stops looking for it, so
  its cached rows take the orphan path, `load_all_records` filters them out,
  `push.changed_files` stops offering its files, ingest skips a whole file with
  any disabled-source record rather than replacing it with the enabled subset,
  and `reports._clauses`/`_dedup_clause` leave stored rows out of every page.
  The detailed policy skip is acknowledged so it is not resent forever; after
  re-enabling the source, `--full` offers files acknowledged while it was off.
  A new reader of either table goes through those, or it draws what the switch hid
- `exchange.py` keeps the Norges Bank walk-back and the negative cache; where
  the rows are written is swappable through `use_rate_store`, which is how the server
  converts against its own `exchange_rates` table instead of a client cache
- All pricing data is in `pricing.py` — update only this file when prices
  change. Source: the LiteLLM pricing database; update `LAST_CHECKED` after
  verifying
- Subscriptions are priced there too, in `PLAN_PRICES`: monthly list prices, tax
  excluded, in periods like `PRICING_HISTORY`'s so a price rise is a new period
  rather than an edit to a shipped one. Two maps per period, because a seat and
  a plan are priced by different fields — a team seat has a rate-limit tier
  as readily as a personal plan does, and `default_claude_max_5x` on a seat is a
  $100 seat rather than a $100 personal plan. `tier_set_price` checks `seats`
  first for that reason. A tier no period names has no price, which is not a
  price of zero: a month priced against one reads as unpriced, because a zero
  beside real spend reads as a month that was free
- A month that changed plan mid-cycle is billed prorated, so it is priced that
  way: `tier_timeline.TierTimeline.stretches` cuts a span at every declared
  change and `pricing.prorated_plan_cost` weights each stretch's monthly rate by
  its share of the calendar month it falls in — never by its share of the
  caller's span, which would charge a week a full month and half a year one. The split is two functions because neither module may
  gain the other's imports — `tier_timeline` imports nothing but the stdlib, and
  the prices belong in `pricing.py`. A stretch has all three tier fields
  rather than the resolved one: the field that prices a stretch is not the field
  that groups it
- A record's `costUSD` is its cost wherever this machine prices it — the JSONL
  parse (`pricing._line_cost`), a cached record (`pricing._rec_cost`) and the
  reports (`aggregate.UsageRecord.cost`) — and `calc_cost` answers only where
  the log had none. One reader pricing from tokens while another kept the
  logged figure put a 24h window above `all_time` on the same corpus, so a new
  read path picks neither on its own
- Cost windows come from `pricing.ROLLING_WINDOWS` (name, span, label). Adding
  one means editing that list plus `_COST_WINDOW_TOGGLES` in `statusline.py`;
  every other key list is derived. `tests/test_window_keys.py` fails if
  something drifts
- `pricing.window_start_epoch()` derives every session/week window start,
  `pricing.pace_days()` reads `CLAUDE_CODE_PACE_DAYS` for both the status line's
  pace segment and `ccu`'s pace line, and `pricing.project_key()` derives every
  cwd→projects-dir name. Do not re-derive any of the three inline
- Which project a record belongs to is `project_identity.py` plus
  `pricing.project_scope()` — `ccreport merge` rules apply to reports and status
  line alike. `scan.project_for_cwd` is the one derivation behind the name a
  parse freezes, for every source. `scan._script_hash()` covers `scan.py` and
  `project_identity.py`, so changing how a name is derived re-parses the corpus
  and editing a report renderer no longer does; the purged logs no re-parse
  reaches are re-derived from their stored cwd by
  `cache_db.restamp_orphan_identities` in the same invalidation
- A bare `ccreport` serves days older than `ccreport.ROLLUP_WINDOW_DAYS` from the
  `ccreport_rollups` table — per-day aggregates built from the post-dedup,
  post-override, post-attribution record stream, never from a `GROUP BY` over
  `ccreport_records`. Any filter, `--json` and `adopt` take the full record path:
  a rollup row is one day of one session and has aggregated away what they
  select on. The rows are valid only against a fingerprint written in the same
  transaction, and it hashes `pricing.py` even though `_script_hash()`
  deliberately does not — a rollup freezes each record's cost and nothing
  recomputes a frozen sum. The fingerprint also includes the account events,
  project overrides and `vibe_account_uuid`, because a rollup freezes those
  read-time attribution answers too
- `ccreport archive` folds the purged half of `ccreport_records` into
  `ccreport_archive` at day grain and deletes the rows. That table is a store,
  not a cache: nothing rebuilds it, and it has the identity raw —
  `project`, `cwd`, `repo`, `dir_prefix` — plus `min_ts`, so `ccreport merge`
  and `ccreport adopt` still re-attribute an archived day. A file is only ever
  folded whole, only when its JSONL is gone from disk, only behind a cutoff that
  is the older of `ARCHIVE_MIN_AGE_DAYS` and the oldest `rate_limit_snapshots`
  reading minus a window span (`ccreport limits` prices a window against the
  records covering its fill span), and never when a change-log event falls
  inside its span — a row that straddled one could not be split by a later
  adoption. Every path that would read a folded file as a file with no spend
  reads the archive instead: `_load_full` adds it as synthetic records outside
  the dedup, `pricing._build_orphan_alltime` adds its costs,
  `load_ccreport_file_identities` returns its directory, `_ccr_totals` counts
  its calls so the sanity check does not fire, and `push.changed_files` skips the
  file outright — the server keys a file on (machine, path) and replaces what it
  has, so offering an emptied one would erase history it is the only copy of.
  `ccreport server push --full` therefore stops being a way to rebuild a server
  from this machine
- The week bucket alone is also split by model family (`week_model_costs`), for
  the `weekly_scoped` quota's segment. `pricing.model_family()` keys both ends —
  the record's model ID when accumulating, the quota's display name when
  rendering — so neither side may match a family inline. It also decides whether
  that segment shows at all: under `SCOPED_MODE=current`, `_scoped_model_in_use`
  matches the quota's family against the families the session's own log has
  (`compute_session_usage`), because a Task subagent spends on the model its
  definition names and stdin only ever reports the selected one. It is cached per file in
  `file_costs.week_model_json`, and an entry whose stored shape gains or loses a
  field — or whose pricing rule changes — needs `cache_db._COST_ENTRY_SCHEMA`
  bumped: mtime and size still match, so nothing else re-scans it and what it
  stored totals as it stands
- Read-time dedup goes through `pricing.dedup_identity()`. It falls back to
  record content when the log had no `message.id` or `requestId`; only the
  log's own key is persisted. Vibe keeps its raw session-qualified keys in the
  local cache; `push._vibe_dedup` alone derives the shared-HMAC wire identity
  from those keys, never from timestamps or token counts
- Which account a Claude record billed to comes from the `account_events`
  change log, not the JSONL — a session log names no account. Slow-path renders
  append an event when the config file names a different identity or tier, and
  `ccreport` stamps each record at read time from the newest event at or before
  it. `cache_db._ACCOUNT_IDENTITY_COLS` answers "same account?",
  `cache_db.effective_limit_tier()` picks the user tier over the org one, and
  `ccreport adopt` claims pre-capture history — the rest is
  `docs/calculation-reference.md` section 9
- External tools never use that timeline. Codex keeps the account ID its log
  recorded. Vibe's logs record none, so `sources.vibe_account_uuid()` reads the
  explicit top-level `vibe_account_uuid` declaration instead: one stable
  Mistral account ID attested by the user for all retained Vibe history on the
  machine, applied by local `_keep` and `push.build_files` at read time. It
  never comes from a current login or from credentials, and changing it moves
  the rollup fingerprint. Push also requires `sources.vibe_dedup_key()`, a
  dedicated secret shared by machines whose copies should dedup; an
  account-covered row without a usable key stays local in `unkeyed_vibe`, and
  its whole file stays pending. Changing the account declaration needs a
  `--full` push; setting a previously missing key needs one only when recovering
  a file an earlier push acknowledged in part. The key itself is write-once for
  a server's Vibe history
- `account_events.source` says which of three things a row is, and the readers
  turn on it rather than on `ts`: a `capture` is a reading of the config file
  and is permanent, a `backfill` is a plan change declared off a billing
  receipt, an `adopt` is the ts=0 claim. `read_latest_account()` selects
  captures alone — it is what `ccreport adopt` copies, and a claim must not
  decide who a machine is — and `_pre_capture_records` takes its boundary from
  them for the same reason. It stays out of `_ACCOUNT_COLS`, so the identity
  comparison and `_ACCOUNT_SELECT` never see it, and `clear_backfilled_accounts`
  is the only delete besides the adoption's
- A tier is a state, not an event: `accounts._carried_tiers` carries an
  account's last reading forward across an event that recorded none, and never
  across a login. An empty tier column means no reading was recorded — the
  columns arrived after the log did, Claude Code refreshes the blob they come
  from only on /login, and a declared plan change records no reading at all — so
  letting one clear the tier would end every declared stretch at the next render
  that read no tier
- `tier_timeline.py` is the declared plan history: the TOML `[[tier]]` format,
  `parse`/`render`, and the bisect that answers a moment with a tier. Both ends
  read it — `ccreport tiers <file>` writes `account_events` rows from it, the
  server stores it per account in `account_tiers` and resolves every folded
  row's tier at read time — so it imports nothing but the stdlib, like
  `protocol.py`. Nothing validates a tier string against a list: the names come
  from Anthropic, and a backfill that refused an unrecognized one would fail on
  the plan it was written to record
- The server's tier is declared, never pushed. A record has none, and a
  client that learned to send one could only stamp the files it still has —
  `push.changed_files` offers a file whose (mtime_ns, size) moved and skips
  archived ones outright, so a corpus whose older logs have rotated away would
  keep NULL whatever `--full` does. `account_tiers` is read once per report and
  passed to the row builders, the way `account_aliases` is, and
  `db.content_stamp` reads its count and max because typing one in has no push
  behind it. `set_account_tiers` replaces one account's rows wholesale: the
  timeline is a document, and merging a paste into what was there would leave a
  change the person deleted still standing
- The timeline is returned on the pull, as `pull.tiers` beside
  the cost rows, scoped to the one account the pull asked about. The server
  takes precedence: `push.store_tiers` replaces that account's backfilled rows with what
  came back, so a `ccreport tiers` run against an account the server declares
  is undone by the next pull, and `ccreport tiers` says so where a server is
  configured. An empty section writes nothing rather than clearing what is
  here — a server nobody typed a timeline into must not delete the declaration
  on the one machine whose person did. `cache_db.replace_backfilled_account`
  inserts OR IGNORE: `account_events.ts` is the whole primary key, so an entry
  at a capture's own instant would take the only record that anyone was
  signed in at that moment, and it is dropped instead. Identity is copied from
  this machine's capture log, never from the wire — the server has a uuid and
  a plan change, which says nothing about who the account is
- How full each rate-limit window got over time is in `rate_limit_snapshots`,
  appended by slow-path renders from the live percentages, so an unobserved
  window leaves no history. `ccreport limits` is the reader: it groups by
  `(window, model, resets_at)` and prices each instance's rise against the
  records covering its fill span. `docs/calculation-reference.md` section 9.7
  has the write gate, the account attribution and the two defects in stored
  history
- NOK conversion uses Norges Bank daily spot rates via `exchange.py`, cached in
  the `exchange_rates` table. Each record's USD cost is converted at its own
  Oslo-date rate, walking back up to 10 days for weekends and holidays. An
  unreachable API degrades to cached rates. Dates the API returned no observation
  for are negative-cached as rate `0.0` (`exchange._NO_OBSERVATION`) and filtered
  out of every lookup by `exchange._read_cached`. Weekends are skipped
  structurally — the series is business-day only — and dates newer than 5 days
  are never negative-cached, since that day's rate may simply not be published
  yet

## Releasing

`docs/releasing.md` covers `just release-prep`, the step past which a release
cannot be undone, the parity rule between `ci.yml` and `publish.yml`, the GHCR
image and the Homebrew formula. Read it before running any release command.

## Changelog

Entries go under `[Unreleased]` at the top of `CHANGELOG.md` and never under a
released heading. `.github/workflows/publish.yml` reads the lines under the
matching `## X.Y.Z` heading, stopping at the next `## `, and that text is the
GitHub Release body — an entry filed under a shipped version is published
against work that already went out.

A released section is `## X.Y.Z (YYYY-MM-DD)`, stamped in by
`scripts/release-prep`. Inside it the subsections are `### Added`,
`### Changed`, `### Deprecated`, `### Removed`, `### Fixed`, `### Security` and
`### Development` (tooling, CI, dev workflow). They stay at `### `, because a
`## ` inside a released section ends the release body there.

## Formatting

`just fmt` runs `ruff check --fix` and no formatter. Line length is 110 and the
wrapping is hand-chosen: aligned SQL, rich column definitions and the status
line's env-var table all read as tables and `ruff format` rewraps them into
prose. Do not add `ruff format` to a recipe.

## Writing prose

This covers output strings, `--help` text, log and error messages, page hints,
docs, comments and docstrings. Test each verb whose subject is a system,
component, file, table, request, record or number: picture the subject
physically doing it. If it cannot, write the verb that names what happens.

- Write is / are / has / contains, not "holds", "carries", "sits", "serves as",
  "represents", "maintains", "features".
- Write arrives / is written / is stored (not "lands"), is in (not "sits in",
  "lives in"), appears / is reported (not "surfaces"), is passed to (not
  "feeds"), reads / receives (not "sees"), is used / takes precedence (not
  "wins", "beats"), stops (not "dies"). In place of "silently" or "quietly", say
  what is or is not logged, printed or returned. Name the reason or the affected
  data in place of "load-bearing", "blast radius", "seam", "gated", "dead".
- Term order: the field's accepted term first (SQLite, HTTP, token pricing,
  packaging), then Claude Code's, Anthropic's or another vendor's documented
  term for behaviour only that vendor has, and a word of our own only where
  neither exists. Technical terms stay: a process holds a lock, a client reaches
  a host, a reading is carried forward.
- One term for each thing and one verb for each action, repeated exactly.

`tests/test_prose_verbs.py` fails on the banned words and prints each file:line.
Add a literal use to `[[allow]]` in `tests/prose_guard.toml` with the reason,
never a figurative one. Of a Python file it reads the comments, docstrings and
strings. `tests/prose_guard.py` is a copy: do not edit it.

## Development

`uv` owns the environment: `uv add <pkg>`, `uv add --group dev <pkg>`,
`uv sync`, `uv run <cmd>`. `uv.lock` is the source of truth, so a package
installed any other way is absent from it and the next `uv sync` removes it.

`just --list` prints every recipe. `just fmt` formats, `just lint-all` runs
every linter, `just test` runs the suite. `just audit` checks the dependencies
for known vulnerabilities over the network, and `.github/workflows/audit.yml`
runs the same command once a week, on every pull request to `main`, and on every
push to `main` except one that changes only `.dogcats/`.

`just fmt` runs `ruff check --fix --unsafe-fixes`, which can delete code. Read
`git status` before it and `git diff` after.

Before committing code: `just lint-all` and `just test` pass on the full, unchanged
suite, and every new public function, route or CLI command has a pytest test
under `tests/`. A subset run, an added `skip` or `xfail`, a loosened assertion
or a new `# noqa` or `# type: ignore` is not a pass. A failure you believe was
already there is still a failure: name it and do not commit around it.

Only documents or issues changed: don't run the full suite or the linters. If documents
changed, run `uv run pytest tests/test_prose_verbs.py`. A small script or recipe
in a text commit gets its own lint and tests, not the full run.

A new secret or data export gets an entry in `.gitignore` and in `.dockerignore`:
nothing prints an error when one is missing.

Ask before `git push` in any form, `git reset --hard`, `git rebase`,
`git commit --amend` on a pushed commit, `git checkout -- <path>`,
`git checkout -f`, `git switch --discard-changes`, `git restore`, `git stash`,
`git clean` or deleting a branch. They publish or rewrite commits, or discard
uncommitted work that no reflog can return.

