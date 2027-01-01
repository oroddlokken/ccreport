# Calculation Reference — Claude Code, Codex, OpenCode and Mistral Vibe Usage & Cost Pipeline

## Table of Contents

1. [Pricing Tables](#1-pricing-tables)
2. [Per-Message Cost Calculation](#2-per-message-cost-calculation)
3. [Usage API Fetch (usage_api.py)](#3-usage-api-fetch)
4. [Cost Aggregation Windows (pricing.py)](#4-cost-aggregation-windows)
5. [Caching Strategy — Unified SQLite Database](#5-caching-strategy--unified-sqlite-database)
6. [Deduplication](#6-deduplication)
7. [Shared Pricing Module & Maintenance](#7-shared-pricing-module--maintenance)
8. [Display & Formatting](#8-display--formatting)
9. [Account Attribution](#9-account-attribution)
10. [Request Speed (speed.py)](#10-request-speed)
11. [Codex Usage](#11-codex-usage)
12. [OpenCode Usage](#12-opencode-usage)
13. [Interactive report startup and diagnostics](#13-interactive-report-startup-and-diagnostics)
14. [Year Recap](#14-year-recap)
15. [Mistral Vibe Usage](#15-mistral-vibe-usage)

---

## 1. Pricing Tables

All pricing data is in `src/ccreport/pricing.py`. Both `usage_api.py` and
`ccreport.py` import from this shared module (see §7).

### Structure

```python
PRICING_HISTORY = [
    {
        "effective": "YYYY-MM-DD",   # date this pricing became active
        "models": {
            "model-id": {
                "input":              $/token,  # base input rate
                "output":             $/token,  # base output rate
                "cache_create":       $/token,  # prompt cache write rate
                "cache_read":         $/token,  # prompt cache read rate
                "input_200k":         $/token,  # tiered input rate (optional)
                "output_200k":        $/token,  # tiered output rate (optional)
                "cache_create_200k":  $/token,  # tiered cache write rate (optional)
                "cache_read_200k":    $/token,  # tiered cache read rate (optional)
                "long_prompt":        tokens,   # whole-prompt tier threshold (optional)
                "input_long":         $/token,  # rates over long_prompt (with long_prompt)
                "output_long":        $/token,
                "cache_create_long":  $/token,
                "cache_read_long":    $/token,
            }
        }
    },
    ...
]
```

Periods are ordered chronologically. Lookup walks **reverse** to find the
most recent entry whose `effective` date is <= the message timestamp.

### Model Resolution

1. Check `MODEL_ALIASES` dict (e.g. `"claude-opus-4-5"` -> `"claude-opus-4-5-20251101"`)
2. Exact match against period's models dict
3. For Claude, substring match: if `key in resolved` or `resolved in key`.
   OpenAI IDs require an exact name or an explicit alias;
   an unknown model must not borrow another model's price (see §11).

### Current Prices

`pricing.PRICING_HISTORY` is the rates, and it is the only copy — a model's rate
is per-period and resolved against the record's own timestamp, so no single
table states it. `pricing.LAST_CHECKED` dates the last verification against the
source (§7).

---

## 2. Per-Message Cost Calculation

The core cost formula is in `pricing.py` and is used by both
`usage_api.py` and `ccreport.py`.

### 200K Tier Threshold

```
TIER_THRESHOLD = 200,000 tokens
```

Each token type is tiered **independently** — the threshold applies per-type,
not to total tokens.

### Tiered Cost Formula

For each token type (input, output, cache_create, cache_read):

```
_tiered_cost(count, base_rate, tiered_rate):
    if count > 200,000 AND tiered_rate exists:
        below = min(count, 200,000)
        above = count - below
        cost = below * base_rate + above * tiered_rate
    else:
        cost = count * base_rate
```

### Whole-Prompt Tier

A model that sets `long_prompt` (Haiku 5.5, at 100,000) is tiered on the whole
prompt instead of per type, and ignores the `*_200k` keys:

```
prompt = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
rates  = *_long if prompt > long_prompt else base
message_cost = Σ count(type) * rates(type)      # output included
```

The per-type rule stays on the models priced with it so their history does not
reprice. Anthropic's page does not say whether cached tokens count toward the
threshold; counting them follows its earlier long-context pricing.

### Total Message Cost (per-type models)

```
write_1h     = usage.cache_creation.ephemeral_1h_input_tokens   # 0 if absent
write_5m     = cache_creation_input_tokens - write_1h
message_cost = _tiered_cost(input_tokens,             prices.input,        prices.input_200k)
             + _tiered_cost(output_tokens,            prices.output,       prices.output_200k)
             + _tiered_cost(write_5m,                 prices.cache_create, prices.cache_create_200k)
             + _tiered_cost(write_1h,                 2 * prices.input,    2 * prices.input_200k)
             + _tiered_cost(cache_read_input_tokens,  prices.cache_read,   prices.cache_read_200k)
```

### 1-Hour Cache Writes

`cache_create` is the 5-minute write rate (1.25x input). A 1-hour write costs
`CACHE_WRITE_1H_INPUT_MULTIPLE` (2x) the input rate of the same tier, which was true
for every Claude model on Anthropic's pricing page on 2026-11-09, so it is one
ratio in `pricing.py` rather than a key per model. Under the whole-prompt tier
it is 2x `input_long` once the prompt is over `long_prompt`. The 1-hour count is
a share of `cache_creation_input_tokens`, never added to it, and is stored as
`cache_create_1h` beside the four counts on `ccreport_records`,
`ccreport_archive` and `server_records`.

### Fast Mode

`usage.speed == "fast"` multiplies the whole message cost, cache writes and reads
included, by the model's `fast` key (`pricing.FAST_KEY`). Only models with a
documented fast price have one: Opus 4.8, Opus 5, Opus 5.5, Fable 5.2 and
Mythos 5.2, all at 2.0. A fast call to a model without the key prices as
standard. The flag is stored as `fast` beside `cache_create_1h`, and is part of
the archive's key so a folded day keeps its fast and standard calls apart.

Both fields reach the server in protocol 6, which prices at ingest from them.
Rows already on the server were priced without them, so `push.RECORD_SHAPE`
moves every machine's policy digest and the next push re-sends each file once
with `replace` set.

### Input Data (from JSONL records)

Each assistant message in JSONL contains:

```json
{
    "type": "assistant",
    "message": {
        "id": "<message_id>",
        "model": "<model-id>",
        "usage": {
            "input_tokens": N,
            "output_tokens": N,
            "cache_creation_input_tokens": N,
            "cache_read_input_tokens": N
        }
    },
    "requestId": "<request_id>",
    "timestamp": "<ISO-8601>"
}
```

Additionally, a JSONL record may have a `costUSD` field. Where it does, that
value is the record's cost for every local reader. `scan.py` stores it,
`aggregate.UsageRecord.cost` reports it, and `pricing.py` totals its windows
from it. `calc_cost` over the tokens is used only where it is absent. The
server prices what it ingests itself, and keeps the client's figure in a column
of its own.

---

## 3. Usage API Fetch

`usage_api.py` GETs the OAuth usage endpoint with the token Claude Code already
has and maps the response onto the `usage` row (§5.2).

### Token Sources

`get_usage_token()`, in order:

1. macOS Keychain, service `Claude Code-credentials` (`CREDENTIALS_SERVICE`),
   via `security find-generic-password`
2. On a miss, `security dump-keychain` for services prefixed with that name,
   newest `mdat` first, capped at `MAX_KEYCHAIN_CANDIDATES` (5) — each candidate
   costs its own serial `KEYCHAIN_TIMEOUT` while the fetch lock is held
3. `~/.claude/.credentials.json`

Both sources contain the same JSON, and `_parse_token` takes
`claudeAiOauth.accessToken` out of it. Steps 1-2 run on darwin only.

### Request

```
GET https://api.anthropic.com/api/oauth/usage      (USAGE_API_URL)
Authorization: Bearer <token>
anthropic-beta: oauth-2025-04-20
```

`USAGE_API_TIMEOUT` (5 s) bounds each attempt and `request_usage_body` makes
`1 + USAGE_API_RETRIES` (3) of them. A status in `_RETRYABLE_STATUS` (429, 500,
502, 503, 504) sleeps `USAGE_API_RETRY_DELAY` (1 s) and retries; any other
`HTTPError` raises on the spot. A `Retry-After` header raises that sleep to at
most `USAGE_API_MAX_RETRY_DELAY` (5 s) — the server picks the delay, we cap it.
401 and 403 skip the fetch-failure backoff: the token is wrong, and a re-login
works immediately rather than after a wait.

`FETCH_LOCK_MAX_HOLD_S` is those constants plus the keychain ones as an
expression, never a literal. A TTL under the real worst case lets the next spawn
call a working holder abandoned and fire a second fetch at an endpoint that, in
the case which got the holder there, is already answering 429.

### Response Mapping

`fetch_usage_api()` reads only these; percentages are `int()` truncations of the
API's float.

| Response location | Fields |
|-------------------|--------|
| `five_hour` | `session_percent` ← `utilization`, `session_reset` ← `resets_at` |
| `seven_day` | `week_percent`, `week_reset` |
| `seven_day_sonnet` | `sonnet_percent`, `sonnet_reset` |
| `limits[]`, first entry with `kind == "weekly_scoped"` and a `scope.model.display_name` | `scoped_percent` ← `percent`, `scoped_model` ← that display name, `scoped_reset` |
| `extra_usage` | `extra_percent` ← `utilization`, `extra_spent` ← `used_credits`, `extra_limit` ← `monthly_limit` |

Extra usage's two amounts arrive in cents and are divided by 100. Reset times
arrive as `resets_at` on each quota — nothing derives them from a clock.

### Omitted Quotas Are Nulls

`write_usage_cache` leaves any column the write dict does not name alone, which
is what keeps a failed cost computation from nulling the cost columns. Quotas
need the opposite, so `main()` writes the twelve `_API_QUOTA_FIELDS` as explicit
nulls and lets the response overwrite the ones it has. The API drops a quota
that no longer applies — no Sonnet cap on this plan, a scoped limit that lapsed —
and without the nulls the last reading would remain after the quota it described.

### Fields Produced

```json
{
    "session_percent": int,
    "session_reset": "ISO-8601",
    "week_percent": int,
    "week_reset": "ISO-8601",
    "sonnet_percent": int,
    "sonnet_reset": "ISO-8601",
    "scoped_percent": int,
    "scoped_model": str,
    "scoped_reset": "ISO-8601",
    "extra_percent": int,
    "extra_spent": float,
    "extra_limit": float
}
```

All fields are optional — present only when the response has them. The Extra
quota has no reset among them: `extra_usage` has no `resets_at`, and its
`daily` and `weekly` members are null even on an account with Extra enabled, so
`ccu` draws that section without a reset line.

---

## 4. Cost Aggregation Windows

`pricing.py` `compute_costs()` produces one cost bucket per window listed below
by scanning all JSONL files under `~/.claude/projects/` and
`~/.config/claude/projects/`. The set is derived from `pricing.ROLLING_WINDOWS`,
so adding a window adds buckets.

### Window Derivation

Given `session_reset` and `week_reset` ISO strings from §3, one helper —
`pricing.window_start_epoch(reset_iso, window_seconds, now)` — derives every
session/week window start, including the statusline's Extra deltas and weekly
pace:

```
if reset <= now:
    window_start = reset          # the window just rolled over
else:
    window_start = reset - window_seconds
```

A plan change rebases a quota's percentage without moving its reset time, and an
early reset (§9.7) clears it the same way, so the window a reading counts can start later than that. `pricing.quota_rebase_epoch(window_start, now)`
answers with the instant it restarted, or None where it did not. It reads the
`account_events` log for the tier changes and the week rows of
`rate_limit_snapshots` for the readings, and hands both to
`windows.observed_rebase` — §9.7's rule, which wants a fall past
`REBASE_DROP_PP` with a change beside it. Both halves, here as there: a receipt
date typed into the timeline while the week is running dates a plan the
readings already counted, and moving the bound onto it prices the week from
that afternoon. An early reset needs no log entry and is dated by the first
low reading. Only samples that share this window's `resets_at` are asked,
because a rollover is a fall to 0% too.

Two readers cut on it: `_parse_window_starts` moves
`week_window_start` there, so `week_cost` and `week_model_costs` value the span
the percentage counted and `week_key` re-scans the per-file entries the previous
bound had cached; and the pace line below (§8.2, `ccu.pace_line` and
`statusline._weekly_pace`) paces against reset minus the rebase. The status line
takes the instant from its slow-path fetch as `tier_changed_at`, since the
render path may not open the cache per frame — `_last_tier_change(week_reset)`
runs before that render writes its own sample, so a rebase is dated from the
next render on.

Window lengths are defined in `pricing.py`: `SESSION_WINDOW_S` (5 h, from
`SESSION_WINDOW_HOURS`) and `WEEK_WINDOW_S` (7 d). A missing or unparseable
reset gives None; the week then falls back to Monday 00:00 local time. Naive
ISO strings count as local time — Claude Code's stdin rate limits arrive as
epoch seconds and are passed on naive, while the usage API sends
offset-aware strings.

### Cost Buckets

The rolling buckets below are generated, not listed: `pricing.ROLLING_WINDOWS`
has each window's key prefix, span and display label, and
`pricing.rolling_cost_keys()` turns that into the `<window>_cost` /
`<window>_project_cost` pair that `cache_db._USAGE_FIELDS` and the statusline's
merge list consume. Adding a window means one edit there.
`tests/test_window_keys.py` fails if the usage table columns, `UsageData`, or
the statusline's per-window env toggles fall behind.

| Bucket | Scope | Time Filter |
|--------|-------|-------------|
| `session_cost` | Only JSONL files matching `session_id` + `cwd` | All time (entire chat history) |
| `session_window_cost` | ALL JSONL files | `timestamp >= session_window_start` (key omitted when the session reset time is unknown) |
| `week_cost` | ALL JSONL files | `timestamp >= week_window_start` |
| `month_cost` | ALL JSONL files | `timestamp >= month_window_start` |
| `six_hour_cost` | ALL JSONL files | `timestamp >= now - 6 hours` |
| `twelve_hour_cost` | ALL JSONL files | `timestamp >= now - 12 hours` |
| `twenty_four_hour_cost` | ALL JSONL files | `timestamp >= now - 24 hours` |
| `seven_day_cost` | ALL JSONL files | `timestamp >= now - 7 days` |
| `thirty_day_cost` | ALL JSONL files | `timestamp >= now - 30 days` |
| `all_time_cost` | ALL JSONL files | No filter (all records) |
| `six_hour_project_cost` | JSONL files matching `cwd` project key | `timestamp >= now - 6 hours` |
| `twelve_hour_project_cost` | JSONL files matching `cwd` project key | `timestamp >= now - 12 hours` |
| `twenty_four_hour_project_cost` | JSONL files matching `cwd` project key | `timestamp >= now - 24 hours` |
| `seven_day_project_cost` | JSONL files matching `cwd` project key | `timestamp >= now - 7 days` |
| `thirty_day_project_cost` | JSONL files matching `cwd` project key | `timestamp >= now - 30 days` |
| `all_time_project_cost` | JSONL files matching `cwd` project key | No filter (all records) |

**Project identification**: `pricing.project_scope()` answers "is this record
the cwd's?" for every cost computation, and both tests it returns come from
`project_identity.py` so the reports and the statusline group identically:

- **By path** — `cwd.replace("/", "-")` → JSONL file paths starting with
  `projects_dir / project_key /`. The trailing separator is what keeps a
  sibling out: `/tmp/proj-other` encodes to `-tmp-proj-other`, which has
  `-tmp-proj` as a bare string prefix.
- **By name** — the project the record was parsed under. This is the only
  handle left on an orphaned record whose directory is gone.

A `ccreport merge` applies to both. The scope's name becomes the merge target,
and its prefixes grow to cover every other project directory that resolves to
that same target, so merged projects share one set of cost windows. Without
merge rules the scope is one directory and one name, and costs a single small
table read per computation.

**Month window start**: First day of current month, 00:00 local time.
**Rolling windows**: 6h, 12h, 24h, 7-day, and 30-day are computed from
`now - N` (local time). These and `session_window_cost` are always computed
fresh (not cached per-file) since the window shifts continuously.
**Cached per-file**: `week_cost`, `month_cost`, `all_time_cost`, and
`session_cost` are stored in the cost cache (see §5.3).
**Per-model week split**: `week_model_costs` is the week bucket alone, split by
model family — the bucket a `weekly_scoped` quota is spent against, so the
scoped statusline segment can price its own window. `pricing.model_family()`
derives the key on both sides: from the record's model ID when accumulating,
from the quota's display name when reading, with everything outside
`MODEL_FAMILIES` (haiku, sonnet, opus, fable) sharing one `other` bucket. Every
path that adds to `week_cost` also adds to the split — the fresh scan, both cached-file
branches, and the orphaned ccreport records — and it is cached per file in the
same row as the totals. No other window has one.
**Missing session window**: without a session reset time there is no window to
total, so `compute_costs` leaves `session_window_cost` out of its result and out
of the cost summary. Callers merge the dict over existing data — a placeholder
`0.0` would overwrite a real total written by a caller that had the reset.

### Session File Identification

For a given `session_id` and `cwd`:
1. Convert cwd to project key: `cwd.replace("/", "-")`
2. Look in each projects dir for:
   - `{project_key}/{session_id}.jsonl` (main session)
   - `{project_key}/{session_id}/*.jsonl` (subagents, tool results)

### Scanning Logic

For each JSONL file:
1. Classify it against the windows: session file, in the session window
   (`mtime >= session_window_start`), in the rolling window
   (`mtime >= thirty_day_start`)
2. Check per-file cache (mtime_ns + size match)
3. If cached AND not in session window AND not in rolling window →
   use cached `week_cost`/`month_cost`/`all_time_cost`/`session_cost`
4. If cached AND in session window or rolling window →
   use cached totals but re-parse for `session_window_cost` and rolling costs
5. If not cached → full parse, compute all bucket contributions

### Per-Record Processing

For each `"type": "assistant"` record in a JSONL file:
1. Extract `message.usage` token counts
2. Call `calc_cost(usage, model, timestamp)` (same formula as §2)
3. Check dedup key (see §6)
4. Add to appropriate bucket(s) based on timestamp

---

## 5. Caching Strategy — Unified SQLite Database

All cached data is in a single SQLite database managed by
`src/ccreport/cache_db.py`:

- **File**: `~/.local/share/ccreport/cache.db` (`$XDG_DATA_HOME/ccreport/cache.db`)
- **Mode**: WAL (concurrent readers, single writer)
- **PRAGMAs**: `synchronous=NORMAL`, `foreign_keys=ON`, `cache_size=-2000`

### 5.1 Tables

Sixteen of them, and this table is the inventory of `cache_db._SCHEMA_SQL` — a
new `CREATE TABLE` there gets a row here.

| Table | Purpose | Consumers |
|-------|---------|-----------|
| `meta` | Global metadata (week/month keys, ccreport version/hash/salt, rollup and orphan fingerprints, migration flags, the update check of §5.7) | all |
| `usage` | Singleton row with fetched usage data + computed costs | usage_api.py, statusline.py |
| `file_costs` | Per-JSONL-file cost totals for compute_costs() | pricing.py |
| `dedup_keys` | Dedup keys of in-window files, linked to file_costs | pricing.py |
| `cache_stats` | Per-session token accumulation | statusline.py |
| `session_costs` | Per-session JSONL cost cache | pricing.py |
| `ccreport_files` | Per-file mtime/size tracking for ccreport | scan.py |
| `ccreport_records` | Parsed assistant message records | scan.py |
| `ccreport_rollups` | Per-day aggregates of the post-dedup record stream, keyed `(day, oslo_date, sid, project, model, account, source, account_uuid, thread_id)`; what a bare `ccreport` serves for days past `ROLLUP_WINDOW_DAYS`. Valid only against `meta.ccreport_rollup_fp`, and derivable from `ccreport_records` | ccreport.py |
| `ccreport_orphan_costs` | All-time cost of records whose JSONL is gone, pre-summed per `(dir_prefix, project, cwd, repo)`. Orphans are most of `ccreport_records` and none can ever change, but `all_time` has no window to bound the walk. Override rules are resolved at read time, so a `ccreport merge` re-groups with no rebuild. Valid only against `meta.ccreport_orphan_fp` | pricing.py |
| `project_overrides` | Manual project-grouping rules (`name` / `remote` / `cwd_prefix` / `cwd_glob` → target), applied by every reader | ccreport.py (write), project_identity.py (read) |
| `project_scopes` | The resolved `(name, prefixes)` scope per cwd (§5.6). No fingerprint of its own — every writer of its two inputs clears it in the same transaction | pricing.py |
| `extra_usage_snapshots` | `(ts, spent)` history of Extra usage spend, pruned at 31 days | usage_api.py (write), statusline.py (read), ccreport.py (read, §9.7) |
| `exchange_rates` | Norges Bank USD→NOK daily spot rates, keyed by Oslo date | exchange.py |
| `account_events` | Append-on-change log of the signed-in Claude account and its tiers, each row marked `capture` / `backfill` / `adopt` by its `source` (§9) | statusline.py (write), ccreport.py (write §9.5–9.6, read) |
| `rate_limit_snapshots` | Utilization samples per rate-limit window, keyed by window instance (`resets_at`); a row only when the whole-percent reading moves. Never pruned (§9.7) | statusline.py (write), ccreport.py (read) |

`project_overrides` is local data by design: merges and renames are stored in the DB,
not in code, so they are never committed.

`ccreport_records` is the only table that grows without bound — orphan
preservation (§5.6) means rows outlive the JSONL they came from. Tens of
thousands of rows after months of daily use.

### 5.2 Usage Data

- **Table**: `usage` (singleton row, `id = 1`)
- **Max age**: 600 seconds, checked via `last_updated` column
- **Early invalidation**: if `session_reset` or `week_reset` time has passed
- **Written after**: each fresh API fetch via `write_usage_cache()`, which
  updates only the keys the write dict has — a column the caller omits keeps
  its stored value, so a failed cost computation cannot null the cost columns
- **Read by**: `read_usage_stale()` — the single SELECT of the row. Freshness is
  the predicate `usage_is_fresh(row, max_age)` over that dict, so the statusline
  reads the row once per render and `read_usage_cache()` wraps the pair
- **Extra blobs**: `_meta`, `_cleaned_session` stored in `meta_json` TEXT column

### 5.3 Cost Cache

- **Tables**: `file_costs` + `dedup_keys`
- **Scoped by**: `cost_week`, `cost_month` and `cost_schema` keys in `meta` table
- **Invalidation**: when week/month keys shift, all `file_costs` rows are deleted (cascades to `dedup_keys`)
- **Entry shape**: `cost_schema` is the payload version (`cache_db._COST_ENTRY_SCHEMA`),
  checked the same way and truncating the same rows. A row predating a field —
  `week_model_json`, added for the per-model week split — or priced under an
  older rule still matches on mtime and size, so nothing else would invalidate
  it and what it stored would total as it stands. Bumping the constant buys one
  full re-scan and makes the whole corpus correct
- **Per-file change detection**: `mtime_ns` + `size` columns, same logic as before
- **Dedup keys**: stored in separate `dedup_keys` table with `(file_path, dk)` composite PK
- **Pre-loaded**: all dedup keys loaded into Python `set` at start of `compute_costs()`
- **Retention**: keys are only stored for files whose `mtime_ns` is inside the widest
  bounded window (the older of the calendar-month start and the rolling 30-day
  threshold, passed in as `dedup_cutoff_ns`); older files' keys are never written and are
  deleted on the next save. Accepted risk: `all_time` is unbounded, so a message id
  shared between a fresh file and one that has aged out counts twice there
- **Bulk save**: `bulk_save_file_costs()` writes the whole dataset in one transaction, but
  only rewrites rows named in its `changed` set — the paths `compute_costs()` actually
  re-scanned. Everything else keeps its row, and so keeps its `dedup_keys` children, which
  a DELETE would have cascaded away. Paths absent from the dataset are deleted;
  deletes are chunked to stay under the bound-parameter limit

**Cache hit logic**:

```
file_unchanged = (cached.mtime_ns == stat.mtime_ns AND cached.size == stat.size)

if file_unchanged AND not in_session_window AND not in_rolling_window:
    # Full hit: use cached week_cost/month_cost/all_time_cost/session_cost
elif file_unchanged AND (in_session_window OR in_rolling_window):
    # Partial hit: use cached totals, re-parse for session_window_cost and rolling costs
else:
    # Miss: full parse, compute all costs, write new entry
```

### 5.4 Cache Stats

- **Table**: `cache_stats`
- **Key**: `session_id`
- **Columns**: `total_in_tokens` (change detector), `cum_fresh`, `cum_cache_create`, `cum_cache_read`
- **Update logic**: same as before — accumulate deltas when `total_in_tokens` changes

### 5.5 Session Costs

- **Table**: `session_costs`
- **Key**: `session_id`
- **Columns**: `fingerprint` (opaque state blob), `cost`
- **State blob**: `_SessionCostState`, JSON, written by
  `pricing._encode_session_state`: a version (`_SESSION_STATE_VERSION`), a
  `_FileCursor(mtime_ns, size, offset, tail)` per session file, and the session's
  dedup keys as 8-byte digests (`_DigestKeys` — the set is only ever compared for
  equality, so it is stored at its smallest), and the `model_family()` of every
  record counted so far. The cost stays in its own column;
  storing it once keeps the two from disagreeing. Declared `INTEGER` in `_SCHEMA_SQL`
  but contains TEXT — SQLite's dynamic typing stores it unconverted
- **The families are stored with the cursors**: a resume scans appended bytes alone, so
  the set has to remember what the bytes before the cursor contained.
  `compute_session_usage()` returns it beside the cost (`SessionUsage`);
  `compute_session_cost()` is that cost alone. The purged-JSONL fallback derives
  the same set from the cached records' `model`. §8.1's scoped section reads it
- **Growth is resumed, not re-parsed**: `_resume_session_cost` skips a file whose
  `(mtime_ns, size)` still match and otherwise re-digests the `_TAIL_BYTES` (256)
  before `offset` — proof the log was appended to rather than rewritten — then
  counts from `offset` on. Fingerprinting whole files made every render of a live
  session re-parse it from line 1, quadratic in the session's own length
- **Full reparse** (`_reparse_session_cost`) when the stored total cannot be
  extended: a counted file gone or truncated, a tail digest that no longer
  matches, or a blob this build cannot read. `_decode_session_state` returns None
  for a truncated blob, a future version, and the pre-incremental md5
  fingerprint, which is read-only legacy — a migration costs exactly one render
- A file that has appeared since the write is only added, so it needs none of
  that. Only whole lines advance `offset`; a writer caught mid-append leaves a
  partial last line and the next render reads it complete

### 5.6 Report Cache

- **Tables**: `ccreport_files` + `ccreport_records`
- **Written by**: `scan.py` alone, whether the reports asked for the parse or
  `push.run_once` did on its way to sending
- **Invalidation**: `check_ccreport_valid()` compares three `meta` keys —
  `ccreport_version`, `ccreport_script_hash`, and `ccreport_schema_salt` (the
  `cache_db.CACHE_SCHEMA_SALT` constant, bumped by hand when a schema or
  serialization change alters the format of stored records).
  `init_ccreport_meta()` writes all three. Any mismatch resets mtime/size to
  force re-parse and NULLs costs for recompute, but preserves orphaned records
- **Per-file change detection**: `mtime_ns` + `size` in `ccreport_files`
- **Records**: stored as individual rows in `ccreport_records`, keyed to their file by an
  integer `file_id` into `ccreport_files` (indexed on `file_id` and `ts`). Every reader
  joins that table back in to answer with the path
  `source` distinguishes `claude`, `codex` and `opencode`; Codex also preserves
  the logged `account_uuid`, `thread_id` and `reasoning_output_tokens` (§11).
  OpenCode preserves provider and reported cost separately from API value (§12).
- **Orphan preservation**: when JSONL files are purged from disk (e.g. Claude Code auto-cleanup),
  their cached records are kept in SQLite. `load_all_records()` picks them out of the
  `bulk_load_ccreport_cache()` result — every cached file whose path was not seen on disk
  this run — preserving historic usage data beyond the ~1 month JSONL retention window
- **Pulled remote costs**: `remote_window_costs` and `remote_day_costs` contain
  what a ccreport server said this account's *other* machines spent, written by
  `ccreport server pull` / `server sync` and read by the status line's cost
  windows and by `ccreport -A`. The server computes the remainder by dedup
  identity — its copy of the asking machine's rows, then any record whose dedup
  key that machine also pushed — so the local half and the remote half add
  without overlapping. Both tables are scoped to the account signed in right now
  on read as well as on write; rows for a previous login stay and are invisible.
  `ccreport` never opens a socket to read them
- **Archiving**: `ccreport archive` folds a purged file's records into
  `ccreport_archive` at (day, oslo_date, sid, project, model, cwd, repo,
  dir_prefix) grain and deletes the rows, marking the file `archived = 1`. It
  only ever takes a whole file, only one already gone from disk, and only behind
  a cutoff that is the older of `ARCHIVE_MIN_AGE_DAYS` back from local midnight
  and the oldest `rate_limit_snapshots` reading minus one window span. A file
  whose span contains an `account_events` row is not archived, so no archived row
  straddles a change of account. Identity goes in raw and the account is
  resolved from `min_ts` at read time, which is what keeps `ccreport merge` and
  `ccreport adopt` working on an archived day. `--dry-run` prints the fold and
  writes nothing. Nothing rebuilds this table — it is the only copy of the days
  it covers, and `ccreport server push --full` stops being a way to rebuild a
  server from this machine once it has rows
  External-tool files are not folded and stay at call grain: their original usage and attribution
  must remain available while model pricing and historical account coverage
  are incomplete. Codex's `archived_sessions` directory is still an input log
  directory and is unrelated to this database archive.
- **Writes are batched**: freshly parsed files accumulate and flush through
  `save_ccreport_files()` every `_SAVE_BATCH` files, one write transaction per batch
- **Cost computation reads it too**: `compute_costs` sums a live file from
  `load_ccreport_records_since` when `load_ccreport_file_meta` says the
  fingerprint still matches the file on disk, and re-parses the JSONL when it
  does not — 90 MB re-parsed per call was ~93% of it. Only per-record facts
  come from the cache; the windows are still derived from `now` on every call.
  Both paths resolve a record's cost the same way — the log's `costUSD` where
  it has one, `calc_cost` over the tokens otherwise — so which one read a
  file cannot change its total. `_rec_cost` is that rule for a cached record
  and `_line_cost` for a parsed line; the orphan pass has only the stored cost
  left to keep. Nothing here writes records back, so files newer than the last
  `ccreport` run cost one parse each
- **The resolved scope is cached per cwd**: `project_scopes(cwd, name,
  prefixes)` contains what `pricing.project_scope` worked out, so a cost
  computation with merge rules in play skips `load_ccreport_file_identities` —
  a GROUP BY over every cached record, 0.020s of an 0.085s call. The row
  has no fingerprint of its own: it is a pure function of
  `project_overrides` and those identities, and every writer of either
  (`add_project_override`, `delete_project_override`, `invalidate_ccreport`)
  empties the table in the same transaction — except `save_ccreport_files`,
  which empties it only when the batch changes some file's
  (repo, cwd, project) identity; a record write by any other route must clear
  scopes itself. Reads check the salt like every other ccreport reader, so a
  stale row format degrades a cached scope exactly as it degrades a freshly
  derived one — to the unmerged scope. A row is also ignored when it no longer
  covers the cwd's own project directories, which is what lets a projects dir
  that appeared since the write show up without waiting for an invalidation.
  The write is best-effort: a failing one costs the next computation a
  re-derivation and nothing else

### 5.7 Update Check

Whether a release newer than this Homebrew install exists, for the status
line's update segment. Only a Homebrew install is checked: a checkout, a
`uv tool install` and a bare wheel each update by a route that has nothing to
do with `brew upgrade`.

- **Keys**: `update_checked_at`, `update_local_version`, `update_latest` in
  `meta`, read and written as a set by `cache_db.read_update_check()` /
  `write_update_check()`
- **Written by**: `update_check.py`, run as `python3 -m ccreport.update_check`
  from a detached spawn on a slow render (`statusline._render_update`), when
  `update_checked_at` is older than `UPDATE_CHECK_INTERVAL_S` (129600 s, 36
  hours). The API call never happens on the render path
- **Source**: `GET api.github.com/repos/oroddlokken/ccreport/releases/latest`,
  unauthenticated. `/releases/latest` skips drafts and prereleases, so
  `tag_name` names the release the tap's formula was rewritten for
- **Install shape**: `update_check.is_brew_install()` matches a `Cellar/ccreport`
  pair in the resolved package path, which covers `/opt/homebrew`, `/usr/local`
  and linuxbrew without running `brew`. The version comes from the installed
  distribution metadata (`importlib.metadata.version`)
- **Comparison**: `parse_version` reads the leading numeric run of either
  spelling, so `v0.2.0` and `0.2.0` order alike and `0.1.1.dev3+g9e7ff54`
  compares as the release it followed. A side that does not parse is never
  newer
- **Unanswered**: `update_latest` empty means the check could not answer — a
  rate-limited 403, an unreachable host, a repo with no release. Only a tag
  above the installed version renders
- **Stamp on failure**: written on every outcome, including the ones storing no
  tag, since it is what paces the spawn
- **Render gate**: the stored tag shows only while `update_local_version` still
  equals the installed version and the stamp is under
  `update_check.UPDATE_MAX_AGE_S` (1.5 days). An upgrade silences the line at
  the next render rather than at the next check

---

## 6. Deduplication

Both `usage_api.py` and `ccreport.py` use the same deduplication strategy.

### Composite Key

```
dedup_key = "{message.id}:{requestId}"
```

- Both fields must be non-empty for the key to be valid
- The first occurrence is kept; subsequent duplicates are skipped

### Fallback Identity

A log missing either field leaves the key NULL, and those records used to be
waved through — a row stored twice then counted twice in every reader.
`pricing.dedup_identity()` supplies a stand-in key:

```
(message.id, sessionId, timestamp, model, all four token counts)
```

Every reader goes through that one function: `ccreport._keep`, the orphaned and
cached-record passes in `compute_costs`, and the JSONL scan itself. Only the
log's own key is ever persisted as a file's
`dedup_keys`; the fallback is a read-time device.

Deliberately narrow. Progressive chunks of one streaming message share a
message id but differ in their token counts, so the fallback keeps them apart —
the real key is what collapses chunks, and they have one. A record with
neither a message id nor a single token is never a duplicate: session and
timestamp alone are not enough to delete a row on.

---

## 7. Shared Pricing Module & Maintenance

All pricing data and cost computation are in a single shared module:

```
src/ccreport/pricing.py
```

`usage_api.py`, `statusline.py`, and `ccreport.py` all import
from this module:

| Item | Location |
|------|----------|
| `PRICING_HISTORY` | `pricing.py` |
| `MODEL_ALIASES` | `pricing.py` |
| `TIER_THRESHOLD` | `pricing.py` (200,000) |
| `LONG_PROMPT_KEY` | `pricing.py` |
| `tiered_cost()` | `pricing.py` |
| `find_pricing()` | `pricing.py` |
| `calc_cost()` | `pricing.py` |
| `compute_session_cost()` | `pricing.py` |
| `compute_costs()` | `pricing.py` |
| `_iter_jsonl_costs()` | `pricing.py` |
| `_parse_window_starts()` | `pricing.py` |
| `window_start_epoch()` | `pricing.py` |
| `LAST_CHECKED` | `pricing.py` |

When updating pricing, only `pricing.py` needs to change.

### Pricing Source

All per-token pricing comes from the LiteLLM open-source pricing database:

```
https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json
```

The `LAST_CHECKED` constant in `pricing.py` records when pricing was last verified.

### Checking for Pricing Updates

Fetch the latest JSON and compare against our tracked models:

```bash
curl -sL "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json" \
  | python3 -c "
import json, sys
data = json.load(sys.stdin)
models = ['claude-opus-5', 'claude-sonnet-5', 'claude-fable-5', 'claude-mythos-5',
          'claude-opus-4-8', 'claude-opus-4-7', 'claude-opus-4-6', 'claude-sonnet-4-6',
          'claude-opus-4-5-20251101', 'claude-sonnet-4-20250514',
          'claude-haiku-4-5-20251001', 'claude-sonnet-4-5-20250929']
for m in models:
    d = data.get(m, {})
    print(f'{m}:')
    print(f'  input:        {d.get(\"input_cost_per_token\")}')
    print(f'  output:       {d.get(\"output_cost_per_token\")}')
    print(f'  cache_create: {d.get(\"cache_creation_input_token_cost\")}')
    print(f'  cache_read:   {d.get(\"cache_read_input_token_cost\")}')
    print()
"
```

You can also check the commit history for Claude-related changes:

```bash
gh api "repos/BerriAI/litellm/commits?path=model_prices_and_context_window.json&since=$(date -v-30d +%Y-%m-%dT00:00:00Z)&per_page=50" \
  --jq '.[] | select(.commit.message | test("claude|sonnet|opus|haiku"; "i")) | "\(.sha[:8]) \(.commit.committer.date[:10]) \(.commit.message | split("\n")[0][:120])"'
```

After verifying, update `LAST_CHECKED` in `pricing.py`.

### Adding a New Model

If the model uses existing pricing (same rates as an already-tracked model), add it to the
latest period that covers its release date. If no period exists for that date, create one.

Example — adding a hypothetical `claude-foo-5-20260601`:

```python
{
    "effective": "2026-06-01",
    "models": {
        "claude-foo-5-20260601": {
            "input": 3e-06,
            "output": 15e-06,
            "cache_create": 3.75e-06,
            "cache_read": 0.3e-06,
        },
    },
},
```

If the model has a short alias (e.g. `claude-foo-5`), add it to `MODEL_ALIASES`.

### Handling a Price Change

If an existing model's pricing changes on a specific date, add a **new period** with that
date and the updated rates. Do **not** modify the old period — that preserves accurate
costing for historical usage before the change.

```python
{
    "effective": "2026-07-01",  # date the new price takes effect
    "models": {
        "claude-opus-4-6": {
            "input": 4e-06,  # new lower price
            "output": 20e-06,
            "cache_create": 5e-06,
            "cache_read": 0.4e-06,
        },
    },
},
```

### Rate Keys

| Key | Meaning | LiteLLM JSON Key |
|-----|---------|-----------------|
| `input` | Input token cost | `input_cost_per_token` |
| `output` | Output token cost | `output_cost_per_token` |
| `cache_create` | Prompt cache write cost | `cache_creation_input_token_cost` |
| `cache_read` | Prompt cache read cost | `cache_read_input_token_cost` |
| `input_200k` | Input cost above 200K context | `input_cost_per_token_above_200k_tokens` |
| `output_200k` | Output cost above 200K context | `output_cost_per_token_above_200k_tokens` |
| `cache_create_200k` | Cache write cost above 200K context | `cache_creation_input_token_cost_above_200k_tokens` |
| `cache_read_200k` | Cache read cost above 200K context | `cache_read_input_token_cost_above_200k_tokens` |

The `_200k` keys are optional. If absent, the base rate applies at all context lengths.

---

## 8. Display & Formatting

This section covers rendering logic for the status line, the reports and the
pages. Separated from computation to keep §1-7 focused on data/logic.

### 8.1 Statusline (statusline.py)

Receives JSON via stdin from Claude Code's statusline hook.

**Input fields used:**

```
cwd                 = .workspace.current_dir // .cwd
model               = .model.display_name
used                = .context_window.used_percentage   # fallback only, see below
cost                = .cost.total_cost_usd
ctx_size            = .context_window.context_window_size
lines_added         = .cost.total_lines_added
lines_removed       = .cost.total_lines_removed
cache_create        = .context_window.current_usage.cache_creation_input_tokens
cache_read          = .context_window.current_usage.cache_read_input_tokens
input_fresh         = .context_window.current_usage.input_tokens
total_in_tokens     = .context_window.total_input_tokens
cur_session_id      = .session_id
```

**Context window:**

```
window      = the auto-compact window, see below
used_tokens = total_in_tokens > 0 ? total_in_tokens : round(window * used / 100)
usable      = USABLE_CTX ? window - 33_000 : window
used_k      = ceil(used_tokens / 1000)
total_k     = ceil(usable / 1000)          # rendered as "1M" once >= 1000
ctx_pct     = min(100, ceil(used_tokens * 100 / usable))
Display: "{used_k}k/{total_k}k:{ctx_pct}%"   # bare "ctx:{ctx_pct}%" with SESSION off
Color:   red >= 70, yellow >= 50, else grey (green when CTX_GREEN is on)
```

`total_in_tokens` is exact and is the same input-only basis `used_percentage`
reports (`input + cache_creation + cache_read`), so `used` is only a fallback for
the two states where the field reads 0: before the first API response, and after
`/compact` until the next call. With neither available, both figures are hidden.

The payload has no field for the auto-compact window: `context_window_size` is
the model's full context whatever is configured. `_configured_window` reads the
setting on slow renders: `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, then the local,
project and user settings files, where `modelSettings[model].autoCompactWindow`
takes precedence over the top-level `autoCompactWindow` in the same file.

`_compact_window` checks that value on every render. Since Claude Code 2.1.336
`used_percentage` is `total_input_tokens` over the auto-compact window, so the
first of these that agrees with it within 1 point is used:

1. the configured window
2. 400k, the default for models with a native 1M context
3. `ctx_size`, which is what auto-compact off and older versions report against
4. the roundest size the percentage allows, for a window set by `--autocompact`
   or by managed settings

Every window is capped at `ctx_size`. With no reading to compare, the first in the
list is used.

The 33k is `AUTOCOMPACT_BUFFER`. Claude Code documents no such number, but its
examples (400k compacts near 367k, 1M near 967k) and logged compactions agree: a
session with an 850k window compacted at 817,681 input tokens. A large tool result
can push a session past the limit before it compacts. Idle compaction, which runs
before the prompt cache expires, happens well below it.

**Cumulative cache hit rate** (from the `cache_stats` table, §5.4):

```
total_in = cum_fresh + cum_cache_create + cum_cache_read
ch_pct   = cum_cache_read * 100 / total_in
Display: "CH:{ch_pct}%"
```

**Usage section** (calls `usage_api.py --session <id> --cwd <dir>`):

Reset countdown format:
```
>= 86400s:  "{d}d{h}h"
>= 3600s:   "{h}h{m}m"
else:        "{m}m"
```

The S window appends the local wall-clock reset time: "2h15m(17:26)". W and the
scoped windows do not — their resets are days out, so a bare clock misleads.

Rate-limit line (SC = session-window cost, WC = week cost):
```
cost_fmt = ceil(cost_val)
Hidden if ceil rounds to 0
Display: "{label}:${cost_fmt}"
```

Session cost sourced from `usage_json.session_cost`.

Sonnet section hidden when `so_pct < CLAUDE_STATUSLINE_SONNET_THRESHOLD` (default 25).

Scoped section (per-model weekly limit, from `limits[]` where `kind` is
`weekly_scoped`) hidden when `sc_pct < CLAUDE_STATUSLINE_SCOPED_THRESHOLD`
(default 25), when `scoped_model` is absent, or when the scope names Sonnet and
the Sonnet section already rendered.

`CLAUDE_STATUSLINE_SCOPED_MODE` gates it further: `always` shows it whatever the
session runs, `off` never, and `current` (the default) only when the session has
spent on the capped model — `_scoped_model_in_use`, which matches the selected
model's name against `scoped_model` and `model_family(scoped_model)` against the
families the session's own log has (§5.5). The second half is what catches a
Task subagent: it runs the model its definition names, spends against that
model's quota, and is never named on stdin. A quota whose model this build does not
recognize is decided by the selected model alone — its family would be
`OTHER_FAMILY`, which an ordinary log's `<synthetic>` records already match.
```
Label: first two chars of scoped_model, title-cased ("Fable" → "Fa")
Display: "{label}:{pct}% ${cost_fmt} {countdown}"
```
The cost is `week_model_costs[model_family(scoped_model)]` (§4) — the scoped
quota's window is the weekly one, so its cost is W's narrowed to the capped
model. Omitted, leaving the segment as it was, when the split names no such
family or has not reached the render.
The countdown is dropped when it renders identically to W's — the scoped quota
usually resets with the weekly one, and the clock only earns its space once.
The pace half stays either way, so the segment still reads standalone:
"W:62% $1236 2d21h/7d(4d2h) +21% · Fa:9% $312 2d21h/7d -32%".
Fetch-only — native `rate_limits` on stdin has `five_hour`/`seven_day` only.

Extra usage hidden when `s_pct < CLAUDE_STATUSLINE_EXTRA_SESSION_THRESHOLD` (default 60):
```
Display: "E:${spent_fmt}/${limit_fmt}"   (trailing zeros stripped)
```

TTL and staleness. S/W arrive on stdin every render, so the fetch clock is only
shown where it still drives something:

```
native rate_limits absent (the fetch IS the S/W source):
  ttl_s = 600 - age;  "TTL:{m}m{s}s" while positive — opt-in, needs
                      CLAUDE_STATUSLINE_TTL=1
  past 0:             not shown until age >= 1800 (STALE_GRACE_S), then red
                      "stale:{m}m" — earlier only if check_fetch_backoff()
                      reports a recorded failure
  age >= 3600:        rate-limit line dropped entirely
native rate_limits present (normal Pro/Max case):
  no TTL at any age
  red "stale:{m}m" only when age >= 3600 AND a fetched field is on screen —
  Sonnet or scoped above threshold, or Extra with spend > 0
  otherwise not shown; S/W stay live however old the fetched fields are
```

Both the grace and TTL being opt-in come from the same fact: the
absent-`rate_limits` case is also the session's first render. Claude Code sends
no `rate_limits` before the session's first API response, so a cache older than
the 600s interval would flag every cold start red, and the countdown would
appear only in that pre-first-message window. That render spawns a full refresh
whose result the next one shows. Set `CLAUDE_STATUSLINE_TTL=1` on a plan that never
receives native rate limits, where the countdown tracks the real S/W source.

A displayed `E:$0` does not qualify as on-screen fetched data: some profiles pin
`EXTRA_SESSION_THRESHOLD` to 0, and an unspent balance cannot move until the
window is exhausted.

The API fetch is conditional (`_api_fetch_needed`). S/W arrive natively on
stdin, so the API is called only when a fetch-only field could change the
render — Sonnet or scoped within `NEAR_THRESHOLD_MARGIN` (10) of its threshold,
Extra with spend > 0 or session >= `EXTRA_ACCRUAL_PCT` (90) — with a
`USAGE_HEARTBEAT_S` (3600) ceiling so cached percentages cannot drift
unnoticed. Otherwise the spawn becomes `--costs-only`, which recomputes costs
and leaves every API column, `last_updated` included, untouched. Because the
skip is deliberate, TTL counts to the heartbeat instead of turning red.

A render whose usage row is still fresh spawns `--costs-only` too, when its own
cost summary has aged past `COST_SUMMARY_MAX_AGE` (900 s) and `HISTORIC_COST` is
on. The row is a global singleton and the summary is keyed by project, so
without this a session in one project keeps the row fresh and every other
project's summary goes unwritten for as long as that session runs — taking
`week_model_costs` with it, which has no column of its own (§8.1). The gate is
`cache_db.is_costs_refresh_blocked()`, the costs lock alone: `is_fetch_blocked()`
also reports the API error backoff, which `try_acquire_costs_lock` ignores on
purpose, and consulting it here would keep the summary from refreshing for the
whole backoff.

That render still needs the `*_project_cost` split, and deriving it walks every
JSONL file in the project. On a 73 MB project whose open session log matches no
fingerprint, that took 0.566 s against an 0.08 s render on two fanless cores. So
a second read follows the miss, with `COST_SUMMARY_FALLBACK_MAX_AGE` (3600 s) in
place of the 900 s. Only the split is taken from it: another project's refresh
moves the row's machine-wide totals without touching this summary. Past an hour
the cost windows show `$total` alone until a refresh is written. The wider read is
never passed to `_fetch_usage`, which gates the `--costs-only` spawn on the fresh read
alone. A hit there would suppress the write the fallback stands in for.

**Historic cost line** (separate from rate-limit line):

Each bucket is controlled by an env var and hidden when value rounds to $0:

| Label | Env Var | Data Field | Default |
|-------|---------|------------|---------|
| 6H | `CLAUDE_STATUSLINE_6H_COST` | `six_hour_cost` | off |
| 12H | `CLAUDE_STATUSLINE_12H_COST` | `twelve_hour_cost` | off |
| 24H | `CLAUDE_STATUSLINE_24H_COST` | `twenty_four_hour_cost` | on |
| 7D | `CLAUDE_STATUSLINE_7D_COST` | `seven_day_cost` | on |
| 30D | `CLAUDE_STATUSLINE_30D_COST` | `thirty_day_cost` | on |
| AT | `CLAUDE_STATUSLINE_AT_COST` | `all_time_cost` | on (shown only when `all_time - thirty_day >= 0.005`) |

The entire historic cost line is switched on and off by `CLAUDE_STATUSLINE_HISTORIC_COST` (default on).

**Per-project cost display**: When a project-specific cost is available and
`ceil(project_cost) < ceil(total_cost)`, the format becomes `LABEL:$project/$total`
(e.g. `7D:$64/$375`). When they are equal or project cost is 0, only `$total` is shown.

**Update available** (`_render_update()`, `CLAUDE_STATUSLINE_UPDATE`, default
on): a line of its own directly under the cost windows, in both layouts —
`↑ ccreport v0.2.0 is available, run 'brew upgrade oroddlokken/tap/ccreport' to
update`. It renders for a Homebrew install alone; every other install shape
leaves the line out. The tag and the gates it passes are §5.7.

**Signed-in account** (`_render_account()`, last line, both toggles off by default):

| Env Var | Field | Renders |
|---------|-------|---------|
| `CLAUDE_STATUSLINE_USER` | `email` | `me@work.example` |
| `CLAUDE_STATUSLINE_ORG` | `organization_name` | `Work AS` |

Both on renders `me@work.example (Work AS)`. The source is the newest
`account_events` capture (§9.1), read after this render's own capture, so a
`/login` shows up on the render that noticed it. Both toggles off skip the
SELECT. Nothing renders before the first capture, and a field the event does not
have is left out rather than shown as empty parentheses.

**Active sessions count:**
```
cutoff_ms = now_epoch * 1000 - 900000    (15 minutes ago)
Count distinct .project values in last 100 lines of ~/.claude/history.jsonl
where timestamp >= cutoff_ms AND project != current cwd
```

### 8.2 Terminal Dashboard (ccu.py)

Calls `usage_api.py [--force]`, renders progress bars + countdowns.

`ccu --json` skips all of this and runs `usage_api.py --raw`, which
prints the untouched `/api/oauth/usage` body. That path bypasses the usage
cache (only mapped fields are cached, never the raw body), so it always hits
the API, and it never records a fetch failure.

Sections, in order: session, week (all models), week (Sonnet only), week
(model-scoped, e.g. Fable), extra usage. The Sonnet and model-scoped
sections are each shown only when their fields are present. The scoped
section's label is taken from `scoped_model` — "Current week ({model} only)"
— so it tracks whatever model the API scopes the weekly limit to. Fable is
sourced from the API's `limits[]` array (`kind: weekly_scoped`), not a
dedicated top-level key.

**Progress bar:**
```
filled = int(pct) * BAR_WIDTH // 100, clamped to [0, BAR_WIDTH]
Display: {filled * '█' in green}{(BAR_WIDTH - filled) * '░' in dark gray}
```

**Countdown:**
```
days > 0:    "{d} day(s) [and {h} hour(s)]"
hours > 0:   "{h} hour(s) [and {m} minute(s)]"
else:         "{m} minute(s)"
```

**Reset line:**
```
midnight:           "Resets in {countdown} on {month day} ({tz})"
today/tomorrow:     "Resets in {countdown} at {time} ({tz})"
else:               "Resets in {countdown} at {time} on {month day} ({tz})"
```

Time format: 12-hour with am/pm, minutes omitted if :00.

**Weekly pace** (`ccu.pace_line`, shown below weekly bar):
```
week_start  = window_start_epoch(reset_iso, WEEK_WINDOW_S, now)   (§4)
span_s      = WEEK_WINDOW_S
if week_start < rebased_at < reset:                              (§4, rebase)
    if read_at < rebased_at: blank                    # the reading predates it
    week_start, span_s = rebased_at, reset - rebased_at
elapsed_s   = now - week_start          blank unless 0 < elapsed_s <= span_s
expected    = min(elapsed_s * 100 * WEEK_WINDOW_S // (span_s * pace_days() * 86400), 100)
delta       = int(actual) - expected
Display: "{el_d}d {el_h}h into 7-day window (pace: {pace}d) — {expected}% expected, {sign}{delta}%"
Colours: >+15 red, >+5 yellow, >-5 green, >-15 cyan, else dim
```

The window is the seven days it actually runs, or reset minus the rebase where a
plan change restarted it; only `expected` divides by `pricing.pace_days()`, which
reads `CLAUDE_CODE_PACE_DAYS` (README) and falls back to 7 for anything outside
1-7. A pace of 5 means the quota is meant to be gone by Friday, so the bar usage
is measured against rises faster than the clock, and on a rebased window it is
that same fraction of what is left. `ccu` names the cut window "window since the
plan changed"; the status line marks it with the dagger `ccreport limits` puts on
such a row, writing "0d4h/1d23h†(1d18h)". Both read the same pace function and
name the pace the same way, the status line writing its window as "7d@5d" once
the two diverge; at the default 7 it stays a bare "7d".

`ccu` prices a percentage its fetch may have cached before the rebase, so
`pace_line` takes `read_at` — the row's `last_updated` — and prints nothing
where the reading is older than the cut. Such a reading counts the allowance
the rebase replaced, and pacing it against the new window reported a whole
week's usage as a first hour: 23% against 0% expected, minutes after a switch.
The status line needs no such guard; its percentage comes from stdin, as fresh
as the render that read it.

**Last fetched:**
```
ago_m = (now - last_updated) / 60
<= 0: "just now", == 1: "1 minute ago", else: "{ago_m} minutes ago"
```

### 8.3 Report Tables (aggregate.py, ccreport.py)

Which rows a report has is `aggregate.py`; what they look like is
`ccreport.py`. The server aggregates through the same functions with no
terminal to render to.

**Aggregation buckets:**

```python
class AggBucket:
    tokens: TokenCounts    # sum of all token counts
    cost: float            # sum of record_cost() for each record
    models: set[str]       # distinct models seen
    count: int             # number of assistant messages
```

**Report types:**

| Report | Bucket Key | Sorting |
|--------|-----------|---------|
| daily | `YYYY-MM-DD` (local time) | chronological |
| monthly | `YYYY-MM` (local time) | chronological |
| project | project name (last path segment) | by cost descending |
| session | session_id | by cost descending |
| account | account label (§9) | by cost descending |
| model | logged model ID | by known cost descending |
| tool | originating tool (`claude` or `codex`) | by known cost descending |

**Token formatting:**
```
>= 1,000,000:  "{n/1M:.1f}M"
>= 1,000:      "{n/1K:.1f}K"
else:           "{n}"
```

**Cost formatting:**
```
>= $1.00:  "${c:.2f}"
<  $1.00:  "${c:.4f}"
```

**Project name derivation:** `scan.project_for_cwd` names every record from
the cwd in its log, for Claude Code, Codex and OpenCode alike, once when
the log is parsed:

1. A cwd under Claude Code's scratchpad, `/tmp/claude-<uid>/<encoded>/...`
   (also under `/private/tmp`, `/var/folders/*/*/T` and
   `/private/var/folders/*/*/T`), can identify the directory it was made for.
   Claude Code encodes every character except ASCII letters and digits as
   `-`. ccreport uses the original path only when exactly one directory
   matches across the filesystem, cached records and logs read in this
   refresh. Otherwise it keeps the logged scratchpad path.
2. The git remote at that directory names the project by its basename.
3. A cwd under `<repo>/.worktrees/` or `<repo>/.claude/worktrees/` uses
   the checkout's remote if it has one, then the checkout's path under rule 4.
   A linked worktree elsewhere (a sibling `~/dev/<repo>-<branch>`) is named
   for its main checkout while git can still say which that is. A deleted
   sibling keeps its own name, since a shared prefix is not evidence.
4. Otherwise the segment under the deepest repo root, else the basename.

A log with no cwd at all is named off its projects-dir name: `-Users-me-git-foo`
-> strip leading dash, split on `-`, take last segment (-> `foo`).

The name is frozen into the cached record, and `_script_hash` covers the code
that derives it, so a change re-parses every live log. A purged log cannot be
re-parsed, so `cache_db.restamp_orphan_identities` re-derives its records from
the cwd they kept in the same invalidation. Rows that stored a remote keep it,
rows with no cwd keep their name, and `ccreport_archive` is not touched; a
`ccreport merge` rule still reaches all three.

**Averages:** Reports with multiple buckets show average per displayed set
and average per all buckets.

### 8.4 Color Thresholds

All ANSI color codes consolidated here:

| Metric | Green (32) | Yellow (33) | Red (31) |
|--------|-----------|-------------|----------|
| Context window % | < 50 | >= 50 | >= 70 |
| Cache hit % | >= 90 | >= 50 | < 50 |
| Usage % (S/W/So) | < 65 | >= 65 | >= 85 |
| Active sessions | — (dim 90: < 2) | >= 2 | >= 4 |

| Cost Range | ccreport.py Style |
|------------|------------------|
| >= $50 | bold red |
| >= $10 | yellow |
| >= $1 | green |
| < $1 | dim green |

---

## 9. Account Attribution

Which Claude account paid for a record. Nothing in the data says so directly:
a session JSONL has no account field, and the config file contains only the
account signed in *right now*. Attribution therefore runs off a captured
timeline of account changes.

### 9.1 Capture

- **Source**: the `oauthAccount` object in the config file
  `statusline.py::_config_json_path()` resolves — the first of
  `~/.claude-config/.claude.json`, `~/.claude/.claude.json` and
  `~/.claude.json` that exists. Which one contains it depends on the install:
  a Linux machine here has the `~/.claude/` copy, macOS the `$HOME` one
- **Capture point**: `statusline.py::_capture_account()`, on every
  slow-path render. The render is the only thing that runs often enough to
  catch a mid-session `/login`; there is no hook for it. The file is a quarter
  of a megabyte, so it is reparsed only when its `(path, mtime_ns, size)` differs
  from the stamp in the session memo — an account cannot have changed in a
  file nothing rewrote
- **Stored — identity**: `accountUuid` (stable key), `emailAddress` (label),
  `organizationUuid` + `organizationName` (which split the same address billing
  through work from the same address billing personally). These four are
  `cache_db._ACCOUNT_IDENTITY_COLS`, and they are what "the same account" means
- **Stored — tiers**: `seatTier` → `seat_tier` (Team seat product, e.g.
  `team_tier_1`; NULL on personal plans), `userRateLimitTier` →
  `user_rate_limit_tier` (per-user bucket, e.g. `default_claude_max_5x`),
  `organizationRateLimitTier` → `organization_rate_limit_tier` (org pool, e.g.
  `default_raven`). `cache_db.effective_limit_tier(row)` resolves the pair the
  limits report shows: the user tier when set, else the org one, because a
  per-user bucket overrides the pool the account would otherwise share
- **Deliberately not stored**: `billingType`, the role fields, `displayName`
- **Read back by the status line**: `cache_db.read_latest_account()`, for the
  email and organization segment of §8.1. The log rather than the config, so the
  segment names the account by the same fields every report attributes records to
- **Written when**: `cache_db.record_account_event()` compares against the
  newest row and inserts only on a difference. This is an append-only change
  log, not a per-render log — the unchanged case costs one SELECT and no write.
  The comparison covers all seven fields, so a seat upgrade or a plan change on
  an unchanged login appends a row: dating a tier change is the point of keeping
  the tiers at all
- **Stamped with the render's instant**, threaded from the slow path as
  `_capture_account(memo, now_epoch)` and on to `record_account_event(now=)`,
  which is the instant `_snapshot_rate_limits` stores its rows under. Taking
  `time.time()` at write time instead put the capture 22 ms *after* a snapshot
  the same render had already taken, and `_index_at` bisects right — so the
  window that opened at a plan change read against the event before it and
  §9.7's Tier column named the plan the account had just left. Rows written
  before this read right regardless: §9.7 attributes a window a change opened
  at the change itself (`WindowInstance.attributed_at`), not at its first
  sample. Nothing rewrites the log
- **Staleness**: the tier fields are undocumented and cached. Claude Code
  refreshes `oauthAccount` on `/login` (`profileFetchedAt`), so a tier changed
  server-side reads stale here until the next sign-in
- **The first row after the columns arrived is not a tier change.** Every event
  captured before them has NULL tiers, so the next capture differs and
  appends — dated when the tiers were first observed, not when they were set
- **Never stored**: an `oauthAccount` with no `accountUuid`. A row here is
  permanent history no later render can correct, so a NULL key is refused
- **Failure mode**: best-effort. A missing, half-written or unparseable config,
  and a database held by another writer, each cost the log one sample and never
  the status line

### 9.2 Attribution

`ccreport.AccountTimeline` reads the whole log once per run
(`cache_db.load_account_events()`), and `_keep` stamps every record —
freshly parsed, cached, and orphaned alike — with the newest event at or before
its timestamp. `account_events.ts` is wall-clock epoch seconds from
`time.time()`; `UsageRecord.timestamp` is timezone-aware, so the lookup
compares `datetime.timestamp()` against it and is zone-independent.

Two consequences of doing this at read time rather than parse time:

- Records older than the first captured event report as `unknown`. The log
  begins when capture began; what ran before it is genuinely unrecorded, unless
  it is claimed by hand (§9.5)
- Nothing is frozen. `CACHE_VERSION` is untouched and no account column exists
  in `ccreport_records`, so a log that later gains an event re-attributes every
  past report on the next run with no re-parse of the corpus

### 9.3 Labels

The email is the bucket label. An email seen under more than one organization
name has that name in its label too (`me@example.com (Work AS)`) — one address can belong to
two separate accounts, and those must not share a bucket. An event with no
email falls back to its `accountUuid`; a record with no event at all is
`unknown`.

### 9.4 Reporting

- `ccreport account` — per-account table, report_project's columns and TOTAL
  row, sorted by cost descending. No `--limit`: an account is a login, so there
  are two or three of them
- `--account` / `-a` — case-insensitive substring filter on the label, applied
  in `_keep` alongside `--project`. Available on every report and on the
  default combined run. `-a unknown` selects the unattributed history
- `--json` gains an `"account"` key per record

The default combined report (no subcommand) prints daily, monthly, project and
session, then appends the account table — but only when
`_accounts_worth_showing()` is true: **more than one distinct account label that
is not `unknown`**. The predicate reads the records `main()` already loaded and
filtered, so the check costs no extra query.

Below two, the split says only what the other tables' TOTAL rows already said,
and `unknown` beside one real account is that account's costs drawn twice — the
pair §9.5 exists to merge, which is why it never counts towards the two.

`ccreport account` is unconditional. It is where someone goes to see the split
the default run declined to volunteer, `unknown` included.

### 9.5 Adopting Pre-Capture History

`ccreport adopt` claims the `unknown` bucket for an account. It writes exactly
one row — `account_events` at `ts = cache_db.ADOPTED_TS` (`0.0`) — with the
identity copied from the newest real capture. §9.2's rule does the rest: an
event older than every record on the machine is the one every otherwise
unattributed record resolves to. No record is rewritten, no cache is
invalidated, and `CACHE_VERSION` stays put.

| Command | Effect |
|---------|--------|
| `ccreport adopt` | Preview, confirm, then write the row |
| `ccreport adopt --yes` | Same, without the y/N prompt |
| `ccreport adopt --remove` | Delete the row; that history reads as `unknown` again |

Rules the implementation follows:

- **The row is a claim, not a capture.** It is stored with
  `source = 'adopt'` and `read_latest_account()` selects `source = 'capture'`,
  so an adoption can never be copied into a fresh adoption, and a log containing
  nothing but an adoption still reports as never captured
- **An empty capture log is refused** (exit 1). There is no identity to adopt
  under until the status line has captured one
- **It never overrides a real event.** The row is oldest, so every capture keeps
  its own span; the adoption gets only what precedes the first one
- **`record_account_event` is unaffected.** Its newest-row comparison sorts
  `ts = 0` last, so a capture still writes on a real change and still writes
  nothing otherwise
- **The preview counts records older than the first capture**, not records
  currently reading `unknown` — the two agree until the first adoption, after
  which the latter is zero and would tell a user re-adopting that there is
  nothing to adopt
- **`--remove` is idempotent** and exits 0 either way. It is the only `DELETE`
  on this table and can only reach `ts = 0`; captures are permanent, and
  dropping one would mis-attribute every record after it, with no error
- **Re-adopting under the same identity is a no-op**; under a different one it
  names the existing claim and replaces it after the same confirmation. "Same"
  is `ccreport._same_account`, over the identity columns only — a tier that
  moved since the row was written does not make it a different account
- **The row's tier columns are NULL.** It claims who paid for pre-capture
  history; which tier that history ran under is not something today's login can
  be asked, and a copied tier would read as a reading and date a tier change to
  the wrong side of itself

### 9.6 Declaring a Plan History

`account_events` records a tier only where a render caught one, so a machine
whose capture started after its first record has no entitlement behind most of
its history and `ccreport limits` prints a fill rate with nothing to set it
beside. The billing receipts have it: each names the line item in force for the
period it covers, an upgrade bills a prorated line the day it takes effect, and
a downgrade appears as the line item on the next renewal — so the receipt date
is the change and the line item is the plan.

`ccreport tiers <file.toml>` writes those dates in. The format is
`tier_timeline.py`: one `[[tier]]` table per change, with `at`, `account`,
and whichever of `seat_tier` / `user_rate_limit_tier` /
`organization_rate_limit_tier` the plan fills. `docs/plans.example.toml` is a
worked file.

| Command | Effect |
|---------|--------|
| `ccreport tiers <file>` | Preview, confirm, then write one row per entry |
| `ccreport tiers <file> --yes` | Same, without the y/N prompt |
| `ccreport tiers` | List what is declared |
| `ccreport tiers --remove` | Delete every declared row; captures are untouched |

Rules the implementation follows:

- **A declared row is a claim, like an adoption.** It has
  `source = 'backfill'`, which `read_latest_account()` and
  `_pre_capture_records` both exclude — a receipt says nothing about who was
  signed in, and a declaration dated after the last render must not become what
  `ccreport adopt` copies
- **`record_account_event` cannot write these.** It compares against the newest
  row alone, which is the right test for a render watching the present and the
  wrong one for a change dated months back. `cache_db.backfill_account_events`
  is the writer, keyed on `ts` through `INSERT OR REPLACE`, so re-running a
  file is a no-op and re-declaring one moment replaces what it said
- **Identity is copied from the log**, never taken from the file: a timeline
  that could introduce an identity could introduce a typo of one, which reads
  as a second account for as long as the rows stand. `account` may name an
  account by uuid or by login email; an address two accounts have used reaches
  neither
- **An account this machine never signed in to is skipped**, by name and out
  loud, so one file covering a person's accounts is copied to every machine
  unedited
- **Nothing validates a tier string.** The names come from Anthropic and change
  without notice; a list here would refuse the plan the file was written to
  record
- **A tier is a state, not an event.** `accounts._carried_tiers` carries an
  account's last reading forward across an event that recorded none, and never
  across a login — an empty tier column means no reading, and letting one clear the
  tier would end every declared stretch at the next render that read no tier
- **The rollups rebuild once.** `_rollup_fingerprint` hashes the log whole, and
  `_plan_archive` leaves out a purged file whose span straddles any event, so a
  declared change is a boundary there too

The server has the same gap and cannot be fixed by pushing a tier per record:
`push.changed_files` offers only a file whose `(mtime_ns, size)` moved and skips
archived files outright, so a corpus whose older logs have rotated away would
keep NULL whatever `--full` does. It stores the same document instead, in
`account_tiers`, typed on `/settings/accounts/{uuid}/tiers`, and resolves every
folded row's tier at read time through `tier_timeline.TierTimeline`. That
reaches every record ever pushed. `db.set_account_tiers` replaces one account's
rows wholesale — the timeline is a document, and merging a paste into what was
there would leave a change the person deleted still standing — and
`db.content_stamp` reads the table so the dashboard's cache notices a
declaration that arrived with no push behind it.

#### 9.6.1 What the plan cost

The timeline says which plan; `pricing.PLAN_PRICES` says what it cost. Monthly
list prices in USD, tax excluded — that figure is the same wherever the payer
lives and a VAT rate is not, so a report wanting the money actually charged is
the place to apply one. Periods like `PRICING_HISTORY`'s, so a price rise is a
new period and a month keeps pricing against the rate in force then.

| Field | Priced by | Example |
|-------|-----------|---------|
| `seat_tier` | `seat_price` | `team_tier_1` → $100/mo, the Claude Code premium seat on Team at the annual rate |
| `user_rate_limit_tier`, then `organization_rate_limit_tier` | `plan_price` | `default_claude_max_20x` → $200/mo |

`tier_set_price` checks the seat first, and that ordering is the whole point of
having two maps. A team seat has a rate-limit tier as readily as a personal
plan does — this org's seat reads `default_claude_max_5x` — so pricing off that
field alone charges a seat whatever the personal plan of the same limit costs.
The two happen to both be $100 today, which is exactly why the ordering has to
be stated rather than discovered later.

A tier no period names has no price. Not zero: an unpriced month and a free one
are different answers, and a zero beside real spend reads as the second.

**Proration.** A plan changed mid-cycle is billed prorated, so a month is
priced that way. `TierTimeline.stretches` cuts a span at every declared change
and returns `(from, to, tiers)` — contiguous, gapless, and with all
three tier fields rather than the resolved one, because the field that prices a
stretch is not the field that groups it. `pricing.prorated_plan_cost` then
weights each stretch's monthly rate by its share of the calendar month it falls
in, splitting a stretch at any month boundary it crosses so each part is
measured against its own month's length. Each is priced at its own start, so a
span crossing a price rise pays the old rate up to it.

Against the month and never against the caller's span. Over the span, a
seven-day range would charge a full month's rate for seven days and half a year
would charge one month's rate for six — the month case is the one where the two
agree, which is why the whole-server tile is what exposed the difference.

The split is two functions because neither module may gain the other's imports:
`tier_timeline` imports nothing but the stdlib, and prices are in `pricing.py`.

A worked month, February 2026 on the receipts behind this feature: 9 days
before the first declared entry, 1 day of Pro at $20 and 25 days of Max 5x at
$100, over a 28-day span — $90.53. The unpriced opening contributes nothing and
does not void the month.

**On the dashboard.** `dashboard._Plans` reads the timeline once per render and
prices any span the page shows, summing across the accounts that page covers.
The `month` breakdown rows get `plan_usd`, `plan_multiple` and `plan_saved`,
attached after the fold rather than inside it: a plan cost is not a property of
any record, and `breakdown()` receives neither the connection the timeline is read
from nor which account a folded row belongs to. Only that dimension gets them —
a model has no subscription behind it, and a day or a week is shorter than the
thing a plan is billed by.

A sixth stat tile, "Value vs plan", sets the page's valuation against the plan
cost over the page's own span: a multiple as the number, the gap in USD and NOK
as the subline. It shows on every page a plan is declared for.

On a model, project or machine page — `dashboard.SLICE_SCOPES` — the numerator
is one part of what the subscription bought while the denominator is all of it,
so the subline ends "— this project alone". That case is worth showing: one
project outrunning the whole plan by itself is the interesting number. What it
must not do is read identically to the whole-server page, which is what the
qualifier prevents.

Proportional attribution was the alternative and is useless here: giving each
project its share of the plan makes every slice show the dashboard's multiple,
so the tile would say nothing about the slice.

**Which span it prices.** A scoped page prices the subscription over the span
its own records cover, clipped to the page's range (`dashboard._active_span`) —
not over the range bounds, which on the all-time toggle run from the server's
oldest record. A project first seen in August priced against every month since
February reads as barely having paid for itself, when over its own life it paid
many times over.

Period pages are the exception and charge their whole period: a month was paid
for whether or not every day of it was worked, and shortening it to the days
with records would flatter every quiet month. The whole-server page needs no
bound — its records are all the records.

Two things in the wording are deliberate. A quiet span is worth *less* than
its plan, and the subline says "less than" rather than printing a minus sign
where a word belongs. And every figure in it is an API-list valuation, not
money anybody was charged, which is why the line ends by saying so.

### 9.7 Rate-Limit Utilization History

`windows.py` has every calculation in this section: the window instance, its
peak and fill span, the `SpendIndex` that prices a span and counts its tokens,
and the `WindowSpend` those produce. Nothing there renders, because the merged
server reports the same windows over the records it has and cannot import a
module that draws rich tables — `ccreport.py` turns them into tables and
`server/limits.py` into pages.

`ccreport limits` reads `rate_limit_snapshots` and `account_events` for how full
each window got and who was drawing on it, plus the records covering the sampled
span for what the filling cost — a sample has a percentage and no tokens, so
the two tables cannot price a window on their own. `main()` still routes it
before the report path, like `overrides` and `adopt`: the window instances bound
the load to the span they cover, and the default report's unbounded one would be
thrown away.

**Window instance** = `(window, model, resets_at, stretch)`, with `resets_at` bucketed to
the whole minute by `cache_db.rl_window_key()`. Samples sharing a reset time are
readings of one 5-hour or 7-day span filling up, which is what makes a peak and a
fill time mean anything; the model is in the key because the scoped limit follows
whichever model it is scoped to, and which model that is can change inside one
week.

A plan change restarts the percentage against the new allowance and leaves
`resets_at` where it was, so one reset time can have two fill curves. The
instance key has a **stretch** index for that reason: `rebase_cuts()`
cuts a group where a reading falls by more than `REBASE_DROP_PP` (5.0) *and* the
plan history records a change within `REBASE_CHANGE_TOLERANCE_S` (an hour) of
the fall. Each cut is a row of its own with its own peak, fill span, rate and
priced spend. `observed_rebase()` asks the same question of one window and
answers with the change rather than the cut, which is what §4's week bound
reads.

Both halves, because neither is evidence alone. Readings fall that far without
any plan change — two machines reading one account quota minutes out of step
fall and recover — and on the merged corpus six of the eight falls past the
threshold had no change behind them, four on an account whose plan never moved.
A change on its own is not evidence either: nothing in a sample names the plan
it was read under, and a window that opened after the switch never fell.

The tolerance is an hour because a change is dated by the render that read the
new config, or by the receipt date someone typed, neither of which is the
instant the quota was rebased — and §9.7's own defect list aside, the falling
sample can precede the capture within one render. An hour is wide enough that
two changes can both be in range of one fall, which a /login writing a
transitional tier seconds before the real one produces; `_change_for` takes the
one closest to the fall, preferring the later where two tie.

An **early reset** is cut without a plan change. Anthropic now and then clears a
running week for everyone and leaves `resets_at` where it was. `_reset_early()`
wants a fall of more than `REBASE_DROP_PP` and readings after it that confirm it:

- to under `RESET_READING_PP` (0.5, so 0% as shown), one reading that is still more
  than `REBASE_DROP_PP` under the old level;
- to more than that, where nobody was working at the reset, `RESET_CLIMB_READINGS`
  (3) in a row that each rise by at most `RESET_CLIMB_STEP_PP` (3.0) and stay that
  far under both of the last two readings before the fall. Both, because a single
  stray high reading is followed by a climb as well.

An idle session drawing an old reading falls as far, but jumps back instead of
climbing. On 3833 stored readings the two together find all five quotas that
started again and nothing else. The cut is one or two readings late.
`observed_rebase()` has the same rule and answers with the instant of the first
low reading. A machine reads its own readings alone, so one that missed the climb
can still disagree with the server, which has every machine's.

The table daggers the Reset of a stretch a rebase opened and dates the split in
a caption, so two rows under one reset time read as what they are. `--json`
has the index as `stretch` and the flag as `rebased`.

Two writer-side defects the reader has to absorb, both found by running this
report on real data:

- **Reset-time drift.** The usage API returns `resets_at` as a float that moves
  by up to a second between fetches of one window (observed: 80 scoped rows
  spanning `1786305599.03`–`1786305600.95`, all of the reset at
  `1786305600`). It is an identity at both ends, so the drift defeated the write
  gate — every render looked like a new window, and one scoped week reported as
  80 single-sample instances. `_rl_sample` now normalizes before storing;
  `_window_instances` normalizes again on read, because the rows already written
  keep their drift forever. The instance reports the bucket, the samples keep the
  float they were stored with
- **Placeholder reset times.** Claude Code sends `resets_at = 9999999999` on
  stdin where it has no real one; rows written before the lookahead check have
  it. `_rl_sample` now refuses anything more than `cache_db.RL_MAX_LOOKAHEAD_S`
  (8 days — one day of slack over the longest real window) past the reading,
  and `cmd_limits` drops the stored ones after the date/window filters. No count
  is printed: it went to stderr for a while, and a note above every run is a
  line nobody reads twice. Every row has its reset time, which is what a reader
  reconciling the table against a stored total needs

Per instance:

| Field | Meaning |
|-------|---------|
| Peak | the fullest reading, raw float as stored. A trailing `*` marks a partial instance: one whose first sample already read `_PARTIAL_OPENING_PP` (5.0) or more, so points filled before capture began. The peak then includes a rise that the Spend beside it does not price, and a caption line says so, naming the opening reading and how long the window had been running (`WindowInstance.partial` / `.started_at` / `.unseen_s`, spans from `_LIMIT_WINDOW_SPAN_S`). The mark is on the opening percentage, not on the delay: idle hours before the first render cost nothing. `--json` has it as `partial`, `window_start`, `unseen_seconds` |
| Samples | how many readings the write gate let through |
| Fill | first sample → **first** sample at the peak. Hours spent at the peak are plateau, not fill, and the value is a floor: the window may have been filling before the first render saw it |
| pp/h | the rise (peak − **first reading taken**) over the fill span. Wall-clock, so an overnight gap between two renders counts as time the window took to fill — the rate to project a reset with, and the wrong one for "how fast does a working hour spend the quota". `None` (rendered `—`) for one sample or a window that never rose while it was watched, never 0, which would read as "not filling" |
| Spend | deduplicated record cost over the **fill span**, so it describes the same stretch of time the rise and the rate do. Filtered to one model family for a scoped window (the model the sample names) and for the Sonnet window (scoped by definition); session and week count every model |
| $/pp | Spend ÷ rise — an exchange rate, not an identity. The rate limit meters something Anthropic does not publish; this prices the points in the only unit this tool has. The footer's is the group's total spend over its total rise, not the mean of the rows: a window that rose one point would otherwise weigh as much as a week that rose forty |
| Cache | `cache_read ÷ (input + cache_create + cache_read)` over the **fill span**, on the same model family the Spend column is filtered to. Cache reads are the cheapest tokens on the corpus, so the column answers "how much of this window's context was already paid for" and says why two windows with the same peak cost different amounts of quota. Output is left out of the denominator: it is the model's answer, not context that was or was not paid for again. `—` where no record priced the span, for the same reason Spend is — a window with no corpus behind it cached an unknown share, not 0%. The footer's is the group's total reads over its total observed input, not the mean of the rows (`windows.group_cache_hit`). `--json` has the two counts as `cache_read_tokens` and `observed_input_tokens`, plus the ratio as `cache_hit_share` |
| Extra | real dollars billed as Extra usage while the window ran, from `extra_usage_snapshots`. Not limited to windows with a Hit, and measured over the window's whole span rather than over the fill — see below. `—` where no reading bounds the span, which is unknown and not $0.00; `$0.00` where readings bound it and it did not move. `--json` has it as `extra_usd` |
| Hit | `round(peak) >= 100`. Rounded to match the write gate, which only passes a whole-percent move — 99.6 is the last sample a full window can leave behind |
| Account / Tier | attributed at `WindowInstance.attributed_at`, via `AccountTimeline.label_at()` / `.tier_at()` — one bisect over the same events, so both answers come off one event. That instant is the plan change that opened the quota where one did, else the first sample. A change opens a quota two ways, and `window_instances` stores the change as `plan_change_at` for both: a stretch `rebase_cuts` cut inside one reset time, and the first instance under a new reset time that opened before the previous instance's reset with a change within `REBASE_CHANGE_TOLERANCE_S` — what a plan change does to the 5-hour window, whose percentage has nothing to fall from (65 stored session instances, two opened early, both beside a change). Attributing at the first sample named the plan the account had just left: the sample precedes the capture by a render, or by 23 ms within one (§9.1), and both are stored. `--json` has `attributed_at` and `plan_change_at` |

The spend join takes the full record path (`load_all_records`), not a `SUM` over
`ccreport_records`: dedup is what makes the number an answer, and summing the
rows raw reported $510 against a stretch that had actually cost $231. A window
that never rose prices as absent rather than as $0.00 — its fill span is a
single instant, and the spend of an instant would read as "this window was
free". So does every window when no corpus loaded at all.

The Extra join is a different series over a different span (`_ExtraIndex`,
`_instance_extra`): the window's own opening (`started_at`, or the first sample
where the type has no derivable span) to its reset, or to now while it is still
open. Deliberately not the fill span and deliberately not limited to windows
with a Hit. Credits are billed by whichever limit ran out, which is rarely the
window being priced — this machine's history has a session window filling while
the week window around it was at 44%, and a session window sampled at 99.0% that
billed $3.42, having run out between two renders. Both would read as $0.00 if
only windows with a Hit were priced. So the column answers "what was billed
while this window ran", and the Hit beside it says whether this window is why.

Windows of one type partition the period, so a table's Extra figures sum to what
that period cost in credits — $6.70 on this machine, the exact cumulative total,
in all three tables. Two types overlap, and each reports the same dollars.

Reconciling the week against the sessions inside it needs one inference: a
reading of $0.00 has nothing behind it, so where the series begins inside a
window at zero, that reading is a baseline of its own. Without it the oldest
window of every type reads `—` however much it billed, since the series can only
have started after that window opened.

The stored series is cumulative dollars within a billing month, so the span is
walked reading by reading rather than subtracted end to end: a value below the
one before it is the monthly reset, and the whole of that value is spend since
it, which is what keeps a straddling window off a negative. Three things the
number cannot say:

- The baseline is the newest reading at or before the window opened and can
  predate it by hours, which pulls spend from before the window into it
- The series is written on slow renders alone and skipped by every costs-only
  refresh, so a window can have no reading at all. Without one at or before the
  opening (or a $0.00 inside it) and one after that, the answer is `—`
- 31 days of retention, so an older window is `—` however full it got

Below each table, one caption line per **partial** window, and nothing else. An
**open** window (`resets_at` in the future) is a row like the closed ones. It
had a caption of its own for a while — its percentage, the rate, the projected
fill at reset, what the points left were worth — and the projection was the part
that was wrong in use: a rate over two adjacent renders extrapolated to a 7-day
reset read 1595%, and even a sound one answered a question nobody reading the
table had asked. `--json` has it as `projected_used_pct`, uncapped and
extrapolated from the last sample (`WindowInstance.projected_pct`), for a caller
that wants it.

**On the server.** A push includes the same samples (`push.build_samples`,
`server/ingest.py`), stored in `rate_limit_samples` keyed on (machine, window,
ts). Nothing is redacted on the way: a sample is a window name, a percentage, a
reset time and a model, and none of those is a project or a session, so a
machine restricting or excluding its projects sends what an open one does.

The merge is what the client cannot do. A quota belongs to an **account**, so
`server/limits.py` groups on (account, window, model, reset) rather than on the
machine, and two laptops signed into one account contribute readings to one fill
curve — each drawn as its own trace, with a bucket that machine took no reading
in left as null rather than 0. The merged group is then cut by
`rebase_cuts` the way one machine's is, and the stretch is in the query
string beside the model and the account: a link with none opens the curve
that opened the window, which is the only one a link written before the split
could have named. The plan changes it cuts on are the *declared* timeline
(`_tier_changes`, over `account_tiers`), because that is the only plan history
the server has — an account nobody typed one for is never cut, however far its
readings fall. Spend, `$/pp` and Cache are the same
`windows.py` functions the CLI's columns read, over `reports.load` bounded to
the window spans: the full record path, because a 5-hour window is priced over
hours and a grouped row has folded the hour away. There is no Extra column —
that series is a reading of one machine's status line and nothing pushes it —
and no Tier column, since the account log stays on the machine.

A window whose first sample resolves to no tier — an event that predates the tier
columns, or no event at all — is left out of the tables without a message, like
the placeholders above (`_tiered`, `cmd_limits`). Its peak and its spend are real
readings with no entitlement behind them, and a table is read down a column: the
row cannot be set beside the one under it. Nothing is deleted, `--json` prints
every instance, and a run whose every window is untiered exits 1 with a reason
rather than printing empty tables. `--since` / `--until` select samples, not instances, so a
window straddling the bound reports the peak, fill time and spend of the part
inside the range. Each window type gets its own table, summarized by instances
seen, how many hit 100%, the max peak and the group exchange rate; `--json`
prints the same structures with raw floats and epochs and no local-time
formatting.

More columns than a terminal has room for, so `_fit_columns` drops Tier, then
Account, then Samples, then Extra until the table fits. Extra is in the list for
the scoped table alone: its Model column is one the other three do not have, and
at 80 columns the first three drops leave it a character short.

**Retention: nothing prunes this table**, decided together with the report that
reads it. The write gate limits one instance to ~100 rows, the report's questions are
about all of history — how often a window ever filled — and a window that filled
a year ago is unreconstructible once dropped: the live percentages were the only
source. The ~100 assumes normalized reset times; against the raw floats one
scoped week reached 80 rows in a day, each a window of its own as far as the gate
could tell.

---

## 10. Request Speed

`ccreport speed` reports how long each model took to answer. The session log has
no latency field, so every figure is derived from line timestamps
(`src/ccreport/speed.py`), and every one is an approximation.

### 10.1 What the log contains

- Each content block of a reply — thinking, text, each tool_use — is its own
  `assistant` line, stamped when that block **finished**. All lines of one reply
  share `message.id` and `requestId`, and repeat the reply's `usage`.
- The request began at the `user` line before the reply's first block: the
  prompt, or the tool_result it answers.
- `type: system, subtype: turn_duration` lines have `durationMs` for a whole
  turn, prompt to done, tool execution and permission waits included. They name
  no model.

### 10.2 Per-request span

`speed.RequestClock` walks one file in order. A `user` line sets the pending
start; the first block of a reply (keyed on its dedup key, else its message id)
fixes `req_start` to it, and every later block moves `req_end` forward. A start
stamped after the block is dropped rather than read as a negative span.
`scan.parse_jsonl` stamps the pair on every line of the reply, so whichever line
is kept by the read-time dedup has it. `<synthetic>` replies are never timed.

| Metric | Formula |
|---|---|
| Latency | `req_end - req_start` |
| Output rate (tok/s) | `output_tokens / latency`, only when `output_tokens >= MIN_RATE_OUTPUT_TOKENS` (100) |
| Turn | `durationMs / 1000`, attributed to the model of the last reply before the line |

Latency includes queueing and prefill. Because a block is written when it ends,
there is no true time to first token: a long thinking block hides when output
began. The 100-token floor applies to the rate alone. Below it the span is mostly
prefill, and on a 21k-request corpus the per-model median moved by less than 5%
from 100 up, where with no floor a model that mostly answers with short tool
calls read at an eighth of its rate.

### 10.3 Storage

- `ccreport_records.req_start` / `req_end`, NULL where the log could not say.
  Cache migration step 16 adds the columns, and the `scan._script_hash` change
  re-parses every live file. Records whose log is already gone keep NULL.
- `ccreport_turns` has one row per turn line, keyed to its file and cascading
  with it. Archiving a file leaves its turns alone, so turn medians survive an
  archive. A resumed session copies the line into a second log, and the report
  dedups on the line's `uuid`.
- `ccreport_archive` gains `timed_n`, `latency_s`, `rate_output` and `rate_s`
  (`speed.SpeedSums`). A median cannot be folded, so a day keeps sums. Rows
  folded before the columns existed read 0, which means untimed.

### 10.4 Report

`speed.fold` keys cells on (period, model). Periods are the local day, the ISO
week (Monday start, `YYYY-Www`) and the month, plus a whole-range fold. Each cell
shows timed request count, median and p90 latency, median turn and median
output rate. A cell that includes any archived day reports means for the whole
cell, marked `†`: latency `Σlatency_s / Σtimed_n`, rate `Σrate_output / Σrate_s`.
Because sums add, a week of archived days weights each day by its requests
rather than averaging daily means. p90 is absent there.

The report reads the full record path, never the rollups, and takes the usual
`--since`, `--until`, `--project` and `--account`. A turn row names a session
but no project, so the filters reach turns through their session: a turn is
included when any kept record shares its session id. `--json` prints one entry
per cell, then one per model for the whole range (`period: null`), with
`estimate` saying `median` or `mean`. The merged counterpart is the server's
`/speed` page (10.6).

### 10.5 Status line

`CLAUDE_STATUSLINE_TOK_S=1` (default off) adds `N tok/s` to the session segment:
the output rate of the session's newest finished reply that clears the 100-token
floor, across the main log and its subagent logs. `pricing._scan_session_file`
already reads the session incrementally for its cost, and it now also passes each
reply line, user line and turn end to a per-file `speed.ReplyTracker`. That
tracker applies RequestClock's rule a line at a time and is stored in the file's
cursor, so a reply that spans two renders is rated whole. A reply counts as
finished when the next reply starts or a turn ends, because until then a later
block can still move its end. The value is stored in `_Fetched.last_rate`
(`_FAST_CACHE_SCHEMA` 9), and `_SESSION_STATE_VERSION` 4 makes stored session
states reparse once. No render reads the record cache for it.

### 10.6 Server

Protocol 3 added the timing. `push._payload_record` sends each record's
`req_start` and `req_end` as this machine derived them: the span is read off
the log's line order, and the server never receives the log. Each file object also
has `turns`, one entry per `ccreport_turns` row with uuid, ts, model,
duration and the account the change log resolves at that instant. A turn sends
no session id and no project, so `redact()` has nothing to strip. A file with a
turn that no account event covers is not offered at all, as with an uncovered record; the
push result counts these as `unattributed_turns`, the push output has a line with the count,
and `ccreport server status` prints the adoption hint.

On the server, migration 11 appends `req_start` and `req_end` to
`server_records` after `dup`, and the script adds `server_turns`.
`replace_file_records` replaces a file's turns along with its records. The
migration backfills nothing. A row stored before the columns existed, or pushed
by a protocol-2 client, has NULL timing until its machine runs
`ccreport server push --full`. Archived files are never pushed
(`push.changed_files`), so the server gets timing only for logs still on disk.

`/speed` (`server/speed.py`) folds the deduped calls in the range toggle with
`speed.SpeedBucket`, giving one row per model and one per machine label under it
when more than one machine contributed. The calls come from
`reports.load_speed`, which goes through `_dedup_clause` like every count. A call
two machines pushed is timed once, on the copy that the dedup kept. Turns are
deduped on uuid, and the first rowid is kept. Every call is counted, timed or not, so a row
can say what share of its calls was measured. Archived sums have no server-side
counterpart, so every figure on the page is a median.

`?account=` and `?project=` take the displayed name. Calls are filtered by
`reports.Filters`, before the dedup. A stored turn has no project, so
`reports.load_turns` keeps the turns whose file has a matching record under the
same account. `scan.parse_jsonl` gives every record of a Claude log one project,
so the match is exact. A project name that the machine did not send is NULL on the records, so neither
its calls nor its turns match a project.

---

## 11. Codex Usage

`codex_scan.py` supplies the Codex records that `scan.py` writes through the
existing file cache. Both `$CODEX_HOME/sessions/**/*.jsonl` and
`$CODEX_HOME/archived_sessions/**/*.jsonl` are inputs, with `~/.codex` as the
default home. There is no credential read or API request. Files are streamed,
and only metadata, turn contexts and usage events are decoded for this reader.
Changed files are fully reparsed using the same `(mtime_ns, size)` contract as
Claude files; unchanged files reuse the cache. A read error propagates so a
partial parse cannot overwrite a complete cache entry. An incomplete final
JSON line is picked up after the next append.

### 11.1 Calls, models and tokens

One `token_usage_record.usage` is one call. `response_id` is its dedup key, and
the reader keeps the originating tool in the dedup identity so another tool's
IDs cannot collide. The `thread_token_usage`, `turn_token_usage` and
`event_msg/token_count` counters are not additional calls. In particular,
repeated cumulative readings and a counter reset do not affect this parser.
Legacy files with only `token_count` are skipped with an explicit diagnostic;
this release does not infer per-call history from cumulative deltas.

The first `session_meta` identifies a file's own thread. Forked files can also
contain their parent's metadata and context: metadata is keyed by thread ID,
inherited calls are left to the parent's log, and
`subagent_history_start_ordinal` excludes inherited contexts from the child's
fallback model. `turn_context.model` is matched by `turn_id`; an unmatched turn
uses the preceding eligible own-thread model, or `unknown`. A diagnostic
identifies that uncertainty. A fork without a history boundary does not use a
preceding model as fallback. User, subagent and guardian-review calls all count.

`session_id` is the root conversation used by the session report; `thread_id`
is retained separately. Models keep their logged IDs, including
`codex-auto-review`, rather than borrowing the parent's selected model.

For supported records, the normalisation is:

```text
input        = input_tokens - cached_input_tokens
cache_read   = cached_input_tokens
output       = output_tokens
total        = input + cache_read + output
reasoning    = reasoning_output_tokens  # already included in output
```

Counts must be nonnegative integers; cache reads cannot exceed input, reasoning
cannot exceed output, and a provided total must equal input plus output.
Nonzero `cache_write_input_tokens` is explicitly unsupported until its rollout
accounting is verified. Such records are skipped with a diagnostic, rather
than guessed into a token category or priced as a free write.

### 11.2 Projects, accounts and durable storage

Git remote, cwd fallback and local project overrides use the same identity
rules as Claude records. The account comes from the owning thread's logged
`creator_account_id`, preserved as `account_uuid`. It is displayed as the ID
plus `(ChatGPT)` when known, or `Codex – unknown account`. A current login is
not historical evidence: neither Claude's account timeline nor Codex's current
credentials supplies a missing account. `ccreport adopt` continues to claim
Claude history only.

Records preserve `source`, `account_uuid`, `thread_id` and
`reasoning_output_tokens`. Rollups retain those fields and include source,
account ID and thread ID in their grouping key. Parser and pricing changes
invalidate the appropriate cached views through the existing fingerprints.
Purged Codex logs retain their individual cached calls; `ccreport archive`
leaves them out so that later price or attribution corrections still have the
original per-call data. A file in Codex's `archived_sessions` directory remains
a discoverable source log, not a ccreport database archive row.

### 11.3 API value and report coverage

`ccreport model` aggregates by logged model, `ccreport tool` by originating
tool, and `--tool claude|codex` filters the normal reports. The ordinary report
includes a model table when Codex records are present and a tool table when
both tools are present. `--models` remains the daily model-breakdown option.
JSON includes source, account ID, thread ID and the reasoning count without
adding reasoning to the total a second time.

OpenAI rates in `pricing.PRICING_HISTORY` are **Standard API value**, not actual
subscription spend or quota usage. For a price set with `request_threshold`,
the full request's input (`input + cache_create + cache_read`) selects the
normal or long-context rates. Above 272,000 input tokens, the long rates apply
to the whole request, including its output. This differs from the existing
Claude per-category 200K calculation; that rule is unchanged. Service-tier
premiums and GPT-5.5 session-wide repricing are not inferred from these logs.

Only verified dated prices are used. A call before its model's earliest
verified pricing period remains unpriced; no later rate is applied to earlier
calls. `codex-auto-review` remains unpriced because its underlying model
has not been established. Its calls and tokens still appear in reports. Rows
containing only unpriced calls say `unpriced`; a mixed row marks its known-cost
subtotal with `*`, and a report note gives the number of unpriced calls. JSON
uses `cost_usd: null` for an unpriced Codex call. Cached input is discounted
API value, not evidence of free subscription use.

Rate and product references, verified 2026-10-15:

- [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)
- [GPT-6 Astra pricing and context rules](https://developers.openai.com/api/docs/models/gpt-6-astra)
- [GPT-6.1 Sol pricing and context rules](https://developers.openai.com/api/docs/models/gpt-6.1-sol)
- [Codex credit pricing and subscription caveats](https://learn.chatgpt.com/docs/pricing)
- [Codex log locations](https://learn.chatgpt.com/docs/reference/troubleshooting)

### 11.4 Server and Claude quota isolation

The push protocol has source, thread ID and reasoning alongside the
account ID and token counts. Codex calls with no logged account remain local;
an unknown model price causes the server to reject the whole offered file,
without advancing that file's watermark. Normal redaction policies still
apply. Server reports can filter by tool and aggregate by model or tool.

Local `-A` pull remains scoped to the current Claude account and Claude data.
It does not fetch or merge other machines' Codex calls. Use server reports to
view Codex across machines.

`ccreport model -A` counts the pulled day rows under their models, so its total is
that of the other `-A` reports. A row pulled before protocol 7 has no model and is
counted as `<no model>`, with a line that says so. `ccreport model -A --json` adds
the pulled rows after this machine's entries. Every entry there has `pulled`, and
`calls`, the number of calls it stands for: a pulled row is one day of one project
and one model on another machine, and an archived one is a day of a session.

The status line, `ccu`, quota guard and both CLI/server `limits` remain Claude
readers. Their local, orphan, archive and remote-cost paths exclude Codex;
adding Codex reporting does not change a Claude quota window's spend.

### 11.5 Synthetic fixtures

`tools/make_synthetic_logs.py --codex <out_dir>` adds a deterministic Codex
home under `<out_dir>/codex` alongside the existing Claude fixture tree. The
Codex fixture has a model change, an inherited subagent history, a guardian in
`archived_sessions`, missing account/context metadata, and repeated cumulative
events. Tests compare each parsed call with independent expected counts and
verify a mixed corpus through cold parsing and warm cache reloads. Existing
Claude fixtures retain their original format and defaults.

## 12. OpenCode Usage

`opencode_scan.py` supplies normalized records through the same `scan.py` writer
as Claude Code and Codex. `sources.py` has the small, explicit source policy
and the `SourceUnit` contract; adding a source does not change which tool owns
Claude's account timeline or quota windows. `ccreport model --tool opencode`
selects OpenCode models, and `ccreport tool` compares the tools. JSON preserves
`provider` separately from `model` and `source`.

### 12.1 Storage, snapshots and cache identity

The reader defaults to `$XDG_DATA_HOME/opencode/opencode.db`, with
`~/.local/share` as the default data home. It opens SQLite read-only and reads
V1 `session`, `project`, `message` and `part` metadata inside one transaction.
It projects usage and identity fields; message text, tool arguments, account
rows and credentials are not imported.

Committed changes can be in SQLite's WAL without changing the main file's
mtime or size. Each session therefore becomes a virtual `SourceUnit` with a
stable path and a fingerprint of its normalized records. The fingerprint
covers token counts, model/provider, timestamps, thread/project identity and
reported cost. Its bounded integer occupies the cache's mtime slot, and the
serialized metadata length occupies the size slot; neither is filesystem
metadata. A concurrent commit is picked up by the next snapshot rather than
mixed into an earlier one.

If the database exists it is authoritative, including when reading it fails.
Only an absent database enables the older `storage/{session,project,message,part}`
JSON reader. The two stores are never summed: old JSON commonly survives a
SQLite migration. Missing stores preserve cached history through the ordinary
orphan path. Malformed metadata and unsupported schemas fail the snapshot,
allowing `scan.py` to retain the previous cache. A populated V2 `session_message`
table is explicitly unsupported; its mere presence while empty is accepted.

### 12.2 Calls, forks and token normalization

A V1 `step-finish` part is one call. Its owning assistant message supplies the
model and provider; message and session totals are not additional calls. A
completed assistant message with positive usage is a fallback only when it
has no `step-finish` parts. An unfinished message is not used as that fallback.
Multiple steps on one message remain multiple calls.

OpenCode's stored input already excludes cache reads and writes, while its
stored output excludes reasoning. The conversion is:

```text
input          = tokens.input
cache_read     = tokens.cache.read
cache_create   = tokens.cache.write
output         = tokens.output + tokens.reasoning
reasoning      = tokens.reasoning       # preserved subset of normalized output
record_total   = input + cache_read + cache_create + output
```

The optional upstream `tokens.total` is not another category. In particular,
reasoning is never added to `record_total` a second time. Negative or malformed
counts fail the snapshot instead of creating a partial cached result.

Ordinary dedup uses the native call ID with the source namespace. A manual
OpenCode fork clones message/part IDs, so ID dedup alone cannot detect its
inherited usage. The reader excludes messages whose original `time.created`
precedes their destination session's `time_created`. This follows OpenCode's
V1 fork transform, which retains original message times. New calls after that
boundary count normally; missing original timestamps fail explicitly.

Subagents retain their own session IDs. The `parent_id` chain provides the
thread root, with cycles rejected. Manual forks need not have `parent_id`, so
this hierarchy is not used to decide which usage is inherited. Project names
reuse the existing cwd, git remote and project-merge rules.

### 12.3 Cost, accounts and retained history

OpenCode's original `cost` is preserved as `reported_cost_usd`, separately from
ccreport's API valuation. It is not copied into the overriding `cost_usd` field.
The source may compute it from provider model rates or from Copilot usage
metadata, and missing rates can yield zero. It is therefore neither proof of
free underlying API usage nor a receipt for the user's bill.
OpenCode's own stats command displays this field with a dollar sign. Its
Copilot branch converts `totalNanoAiu / 100_000_000_000` before storing the
value; ccreport preserves that result, not the original nano-AIU counter.

ccreport prices supported models through `pricing.py`; provider and the raw
model name remain available independently of pricing aliases. Unknown models
or unsupported pricing periods are unpriced, with the same partial-total and
JSON-null behavior as Codex. Raw reported cost is retained even when the
standard API value is unknown.

Account identity is always unknown for this import. A provider identifies a
route to a model, not a billing account. Neither Claude's account timeline nor
OpenCode's current credentials are used to invent historical attribution.
These records are local; the push account guard excludes them. Local `-A`
pulls remain Claude-only. Purged OpenCode usage stays at call grain so future
price and identity corrections remain possible.

OpenCode does not contribute to Claude's status line, `ccu`, quota guard or
`limits`. The reader does not manufacture per-call speed from a message span
that may cover several steps; request timing remains unavailable.

### 12.4 Evidence and tests

The supported format was checked against OpenCode 1.18.32 and a local V1
corpus. V2 has schema evidence but no populated local fixture from production,
which is why it is rejected explicitly. Source references:

- [V1/V2 SQLite schema](https://github.com/anomalyco/opencode/blob/v1.18.32/packages/core/src/session/sql.ts)
- [Step-finish recording](https://github.com/anomalyco/opencode/blob/v1.18.32/packages/opencode/src/session/processor.ts)
- [Usage conversion, cost calculation and fork transform](https://github.com/anomalyco/opencode/blob/v1.18.32/packages/opencode/src/session/session.ts)
- [OpenCode's own output-plus-reasoning statistics](https://github.com/anomalyco/opencode/blob/v1.18.32/packages/opencode/src/cli/cmd/stats.ts)

`tests/test_opencode_scan.py` covers WAL-only changes and snapshot isolation,
multiple parts, fallback usage, forked history, child sessions, legacy/SQLite
overlap, metadata fingerprints, malformed data, unsupported V2 and the absence
of credential/account reads. Integration tests cover the shared cache and
report pipeline separately.

## 13. Interactive report startup and diagnostics

A local terminal report shows a transient status while logs and exchange rates
load. It looks for a saved rendering in `report-preview.json` beside `cache.db`
only when the last completed index is unknown or at least 24 hours old
(`startup.PREVIEW_STALE_AFTER_S`). Warm runs print a single report. When a
snapshot is shown, the final report is labelled **Updated report**; otherwise
it prints normally. The status disappears before the final report is rendered.
A snapshot matches only
the same CLI options (excluding `--debug`), enabled sources, installed package
version, configuration file contents and terminal width.
It is labelled cached with its save time and remains in scrollback while the
normal refresh runs. Missing, corrupt, incompatible or differently scoped
snapshots are ignored. JSON and non-terminal stdout skip both preview and
snapshot writes. Terminal detection uses `sys.stdout.isatty()`, so `FORCE_COLOR`
does not enable preview output in a pipe.

The normal renderer emits its updated tables while Rich records that output;
the plain text is saved only after the complete rendering succeeds. This adds
no second database load, deduplication or aggregation. There is one snapshot,
limited to 1 MiB, atomically replaced with mode 0600. A larger report removes
an older snapshot rather than leaving it as the last successful rendering.
A dated snapshot can be stale; it retains the prior exchange rates, account
attribution and project names until refresh completes. It is not used to
calculate any new total. The first run after upgrading has no snapshot.

`startup.ReportRun` atomically replaces `startup-timings.json` beside the
client database. It records the latest local report's phase durations, counts,
active phase stack and status; writes are best effort. Nested durations overlap,
and exchange-rate prefetch overlaps corpus loading. Discovery, cache
validation, changed-file parsing, record loading/rollups, rollup construction,
exchange-rate wait/loading and rendering are measured separately. The shared
`meta.ccreport_indexed_at` timestamp is written by `_load_full`,
`_load_with_rollups` and `push.refresh_cache` after `_refresh_changed_files`
returns, provided no file was unreadable. A rollup rebuild passes its refresh
result into `_load_full`, so it stamps only once. The scanner source stays
unchanged to preserve its parse fingerprint across this feature's upgrade.
Even an all-hit report or push commits this one metadata write; cached files
and records are untouched. A single SQLite upsert keeps the later completion
time when processes overlap.
Failed or cancelled scans leave the previous value intact. The age message
reads this key after printing initial feedback; it never derives age from
log mtimes or the diagnostic JSON. An empty but successfully indexed corpus
still records a completed diagnostic run, while the CLI returns exit status 1.

Both the saved report and diagnostic JSON use explicit UTF-8 encoding. A phase
is marked stopped only when an exception leaves that phase; an outer exception
already under handling does not mark a successful phase as stopped. Until the
first completed scan, the index time is unknown. `--debug` echoes durations to
stderr.

## 14. Year Recap

`ccreport wrapped` (`wrapped.py` for the numbers, `ccreport.report_wrapped` for
the cards) reads the full record path, so its totals are those of the other
reports over the same days. The default range is the 12 months ending today;
`--year`, `--from` and `--to` override it. Unlike `--until` on the other
reports, which stops at that day's midnight, the last day is included.

| Card | Rule |
|------|------|
| Totals | Every record, calls summed over `count` |
| Top models | Cost by `short_model`, `<...>` pseudo-models left out |
| Active days, streak, break | Local days with a non-synthetic call. A break lies between two active days |
| Peak weekday | Calls by local day |
| Peak hour | Local records with `count == 1`. An archived row standing for more calls is stamped with its last one, so it has no usable hour. The card prints the share covered |
| Value vs plan | Claude records against `prorated_plan_cost`, both from the later of the first record and the first event with a known price |
| 5-hour limit, weekly limit | Distinct `session` or `week` reset times with a sample in range, and those where `hit_limit`. The time runs from the window opening to the first sample at 100%, fastest window first; with no hit, to the peak of the fullest one. After a mid-window plan change it runs from the first sample on the new plan |

A card with no data is omitted. An `account_events` row with no tier is skipped
as no reading unless its source is `backfill`, which declares a plan that ended.

`-A` adds the pulled day rows to the totals, models, projects, days and plan
value. They have no session or hour, so those figures stay local. A row pulled
before protocol 7 has no model: it counts in every total, is left out of Top
models, and the command says so until the next pull replaces it.

`--as SERVER` picks the push.toml entry whose URL contains SERVER and folds every
project that server gets unnamed (`push.names_project`, the predicate `redact`
applies) into one `Other projects` row, along with pulled rows that have no
project. This happens before the projects are counted, so the persona and the
project count use one project in place of the hidden ones; totals do not move.
`--exclude PROJECT` folds into the same row every project whose name contains
PROJECT, ignoring case. It repeats, and adds to what `--as` hides.

The persona is the first match, in this order; the thresholds are constants in
`wrapped.py`:

| Persona | Condition |
|---------|-----------|
| The Rate-Limit Regular | At least 2 weekly windows hit, and 25% of those seen |
| The Night Owl | 35% of timed calls from 22:00 to 05:00 |
| The Early Bird | 30% of timed calls from 05:00 to 09:00 |
| The Weekend Warrior | 40% of calls on Saturday or Sunday |
| The Daily Driver | A streak of 30 days |
| The Monogamist | One of several projects took 70% of the cost |
| The Project Hoarder | 20 projects, none with 25% of the cost |
| The Steady Producer | None of the above |

## 15. Mistral Vibe Usage

`vibe_hook.py` and `vibe_scan.py` support new Mistral Vibe v3.2.9+ calls through
opt-in `pre_llm` and `post_llm` hooks. `vibe_history.py` imports retained
v3.2.9+ unified journal history. Older Vibe versions and legacy formats are
outside this milestone.

### 15.1 Hook collection and privacy

`ccreport-vibe-hook` is a stdlib-only console command. The two hook entries in
`~/.vibe/hooks.toml` call that same command; README has the exact TOML. The
command appends compact JSON lines under a per-session lock, then exits without
stdout. Expected payload and I/O errors go to `errors.log` and still return zero.

The root is `$XDG_DATA_HOME/ccreport/vibe-hook`, or
`~/.local/share/ccreport/vibe-hook` when `XDG_DATA_HOME` is unset. Each session
has one `<sha256(session_id)>.jsonl` file. The root and `.locks/` are mode 0700;
event, lock and error files are mode 0600.

Every event contains a schema version, event name, collector receipt time,
session ID, parent session ID, turn ID, agent name and cwd. A `pre_llm` event
adds `model`. A `post_llm` event adds `finish_reason` and `usage`, with the six
counts `input_tokens`, `output_tokens`, `total_tokens`, `cached_input_tokens`,
`cache_write_tokens` and `reasoning_tokens`; provider-null usage stays null.

Vibe sends `transcript_path`, response text and tool calls to the hook process.
The collector does not project those fields, prompts or tool inputs into an
event, and never opens the transcript. Session and turn identifiers and cwd are
usage metadata, so the directory permissions above are part of the format.

### 15.2 Pairing, call identity and retention

The collector file is append-only. `vibe_scan.py` reads it whole on every
changed-file parse and recomputes pairing; no second state database exists.
Identity for a match is the exact tuple `(session_id, parent_session_id,
turn_id, agent_name, cwd)`.

A pre event adds one pending call and increments the parser's generation. For a
post event:

1. One pending call with the same identity supplies the model and is removed.
2. Several matches make the post ambiguous: those pending calls are cleared,
   and the post keeps its tokens with model `unknown`.
3. With no match, a post identical to the last post in generation, identity,
   finish reason and normalized usage is an immediate duplicate delivery and
   is skipped. Any other unmatched post keeps its tokens with model `unknown`.

A turn can contain several model calls; sequential pre/post pairs in one turn
therefore produce separate records. Vibe supplies no call ID or event timestamp
in these payloads, so arbitrary reordered duplicate delivery cannot be
distinguished from a new identical call. The format assumes call-order delivery
within each session file.

The post event's line number is its stable call identity:

```text
message_id = <session_id>:<post_line>
dedup_key  = vibe:<session_id>:<post_line>
```

Appending never moves an earlier line, so a restart or later scan keeps the
same keys. Copying a file also copies its keys, and the normal source-aware
read-time dedup applies. Independently collected files can assign different
lines to one call; the shared wire key cannot dedup those copies. The cache
keeps these raw keys; push derives its keyed wire key from the session ID and
post line as section 15.4 describes. Do not rotate or truncate these files in
this milestone; line numbers would stop being durable identities.

Pending pre events at EOF, unmatched or ambiguous posts, provider-null usage
and skipped duplicates produce a `SourceImportWarning` with counts. Null usage
adds no record. The reader ignores an unterminated final line. Before the next
append, the collector truncates only that incomplete tail under the session
lock, so a stopped writer cannot join new JSON to it. A malformed complete line
or invalid token invariant raises `VibeReadError`; `scan.py` marks that file
unreadable and does not replace its previous cache.

### 15.3 Token normalization

Vibe's current `formats.py` documents cached and cache-written tokens as parts
of input. Its provider adapters normalize reasoning into output. The conversion
is:

```text
ordinary_input = input_tokens - cached_input_tokens - cache_write_tokens
output         = output_tokens
cache_read     = cached_input_tokens
cache_create   = cache_write_tokens
reasoning      = reasoning_tokens       # preserved subset of output
record_total   = ordinary_input + output + cache_read + cache_create
               = input_tokens + output_tokens = total_tokens
```

Every count must be a nonnegative integer, not a boolean. The reader also
requires `total_tokens == input_tokens + output_tokens`,
`cached_input_tokens + cache_write_tokens <= input_tokens`, and
`reasoning_tokens <= output_tokens`. A violation is rejected rather than
assigned to a guessed category. Reasoning is never added to the total twice.

### 15.4 Reports, accounts and boundaries

For hook-collected records, the post event's collector receipt time is the
record timestamp. Vibe supplies no event timestamp in those payloads, so
local-day bucketing and pricing-effective-date selection are approximate.
Historical records use the journal timestamp described in section 15.6.
Project, cwd and repo use `scan.project_for_cwd` and the normal merge rules.
`thread_id` is the event's own session ID; the single parent ID in the payload
is not enough to invent a root chain. Request-speed start and end remain null.

`source="vibe"`, the reasoning count and thread ID survive cache serialization,
rollups and JSON. Provider, reported cost and logged cost are null. Vibe's logs
supply no billing account, so the record cache's `account_uuid` is null. Local
reports render `Mistral Vibe – unknown account` until the user declares one.

Both Vibe settings are read from `vibe.toml`, beside `ccreport.toml`, so the
secret stays out of a config file kept in a dotfiles repo. `ccreport.toml` is
read only for a setting `vibe.toml` does not have. A `vibe.toml` that cannot be
read, or an invalid value in it, gives no setting rather than the one in
`ccreport.toml`: an old dedup key would send records the server cannot dedup.

The top-level `vibe_account_uuid` key is an explicit,
non-empty string containing the stable Mistral account ID. It is the user's
attestation that one account paid for all retained Vibe history on this
machine, not a timed login history. ccreport never reads Vibe credentials, calls
`/users/me`, or consults Claude's `account_events` for this attribution. A
missing value gives no declaration; a blank or wrong-type value prints a
warning and gives no declaration.

Attribution is read-time, in `_keep` for local reports and `build_files` for
push. It therefore covers fresh imports, existing cache entries, rotated
journal history and orphaned files without a schema migration; purged-log rows
that a re-parse cannot reach are covered too. Live files still follow the
normal config-hash invalidation. A declaration overrides the Vibe record's
stored UUID; without one, a stored non-NULL UUID remains usable. The rollup
fingerprint includes the declaration
because a rollup freezes account identity. Local and pushed labels use
`<id> (Mistral Vibe)`; `ccreport adopt` remains Claude-only.

The top-level `vibe_dedup_key` is a separate non-empty string containing a
long random secret. The user copies the same value to every machine whose
copies should dedup; different values intentionally produce different wire
keys. It is not the account ID, a push token or the redaction salt, and it is
never sent to the server. A missing, blank or wrong-type value gives no key and
prints the same kind of configuration warning as the account declaration.

Identified records with a usable keyed identity push under protocol 8 and
appear in merged server reports when `CCREPORT_SERVER_SOURCES` includes `vibe`.
Update the server before the client. Records without an account stay local and
are counted in `PushResult.unattributed` and `unattributed_vibe`. Account-covered
records without a usable key stay local too, counted separately in
`unkeyed_vibe`; they are not sent with `dk=None`, which would count every copy.
Turns without an account are counted as `unattributed_turns`. The push output
has one line for each reason, and `ccreport server status` names the missing
setting or the command that fixes it.
After changing the account declaration, `ccreport server push --full` offers
files whose watermark already moved. A file with any record missing an account
or usable key, or any turn missing an account, is not offered at all, so setting a
previously missing key leaves that file pending rather than moving a partial
watermark; the next push offers the whole file. A file with a missing, non-string
or otherwise malformed stored Vibe identity is left out in the same way instead of
aborting other files.
`push_to` captures both Vibe settings before payload construction and redaction,
and keeps the replacement stamp while any pending file was rejected, not offered
or skipped as an unchanged fingerprint, so the next offer replaces the old
fingerprint instead of reading as unchanged. A source-policy skip has a detail
and is acknowledged instead, so a disabled source is not resent forever. Ingest
skips the whole file when any record's source is disabled, before replacement
can erase the other rows; after re-enabling the source, `--full` offers files
acknowledged while it was disabled. The client also refuses an invalid Vibe wire
key after redaction before any transport. Removing either declaration leaves
already stored server rows in place, because no partial or empty replacement is
offered. One mutable
account value cannot represent account switches; those need dated evidence
rather than a guessed history.

Treat `vibe_dedup_key` as write-once for each server's Vibe history. Changing it
makes new keys unable to dedup with rows stored under the old key, and a full
push replaces only this machine's rows. A coordinated rotation requires
updating every machine and clearing or rebuilding the affected Vibe history on
the server; ccreport does not automate that.

A restricted or excluded Vibe record loses its project, cwd, repo, session and
thread fields, and its `mid` becomes null. Every pushed Vibe `dk`, open or
redacted, comes from `_vibe_dedup`. Its format is
`vibe-hmac-v1:<namespace>:<64 hex characters>`, with `history` or `hook` as the
namespace. The HMAC-SHA256 material is the domain separator `ccreport`, the
version `vibe-dedup-v1`, the namespace, the stored session ID and the call ID:
the journal completion `action_id` for history, or the collector post line for
hook records. The dedicated `vibe_dedup_key` keys the HMAC. Redaction preserves
a valid existing wire key rather than hashing it a second time; payload
construction requires the raw cached identity and rejects malformed or
HMAC-prefixed substitutes.

The session ID qualifies Vibe's session/task-scoped action IDs, and the post
line distinguishes calls within one hook file. Timestamp, model and token
counts are not inputs: a copied call dedups even when its reported usage
differs, while distinct action IDs, sessions or lines with identical usage stay
distinct. Machines sharing `vibe_dedup_key` share keys across push tokens,
salts and open or redacted policies; the server dedups on
`(source, account_uuid, dk)`. The result is a stable, correlatable pseudonym,
not anonymization. Copying a hook file preserves its line identities, but
independently collected files that assign different lines to one call do not
dedup. A record with no usable stored identity or key stays local rather than
receiving a content-derived fallback. The file path remains the server's
per-file replacement key and can identify a session file; redaction applies to
record fields. No global `REDACTION_SHAPE` bump is needed for this Vibe-only
shape because no server accepted Vibe records under the old shape.

The client applies `pricing.has_pricing` before it offers a Vibe file. One
record without a verified dated price keeps its whole file local, and the push
output counts those records and names their models; the file's watermark does
not move. The server applies its ordinary pricing rule to anything offered: a
model without a verified dated price rejects the whole file rather than storing
zero. It also checks that reasoning output is a subset of output tokens. Models
without a verified price remain `unpriced` locally; no rate is borrowed from
another Mistral model. Mistral Large 4 and Mistral 5 Flash use the launch prices
in Mistral's official announcements, including cached input.
`ccreport archive`, local `-A` pull and request-speed reporting remain
unsupported for Vibe, and `load_speed` excludes its null-span rows. The status
line, `ccu`, quota guard, `limits` and quota spend reads remain Claude readers.

`sources` defaults to all four tools. An explicit list without `vibe` stops
discovery and hides its cached rows from reports and push without deleting
them. The server's matching source switch skips a whole file when any record's
source is disabled and hides stored rows without deleting them. Its detailed
policy skip is acknowledged by the client; run `--full` after re-enabling the
source to offer files acknowledged during the disabled period.

### 15.5 Evidence and tests

Current-source references:

- [Hook payload construction](https://github.com/mistralai/mistral-vibe/blob/main/harness/runtimes/python/python/mistralai_vibe_local_harness/vibe/_hook_runner.py)
- [Usage protocol and total invariant](https://github.com/mistralai/mistral-vibe/blob/main/harness/runtimes/python/python/mistralai_vibe_local_harness/protocol.py)
- [Provider usage normalization](https://github.com/mistralai/mistral-vibe/blob/main/harness/runtimes/python/python/mistralai_vibe_local_harness/vibe/completion_profile/formats.py)
- [Vibe hook and session documentation](https://github.com/mistralai/mistral-vibe/blob/main/vibe/plugins/builtins/vibe/skills/vibe/SKILL.md)

`tests/test_vibe_hook.py` covers field projection, privacy, permissions,
fail-open diagnostics, invalid payloads and concurrent appends.
`tests/test_vibe_scan.py` covers pairing, several calls per turn, duplicate
pre/post delivery, unmatched and ambiguous posts, null usage, restart appends,
partial and malformed lines, token invariants, and resume/fork/subagent identity.
`tests/test_scan_vibe_integration.py` covers discovery, cache writes and
preservation, script-hash invalidation, source switching, CLI filtering,
source-aware dedup, the unidentified push guard, and declared attribution for
orphaned records and rollups.
`tests/test_vibe_history.py` covers core/action duplication, replay conflicts,
rotation, missing journals and timestamps, model evidence, metadata fallback,
hook cutoffs, partial lines and privacy markers.
`tests/test_vibe_history_integration.py` covers lazy virtual discovery, cache
reuse, rotation through SQLite, malformed-input preservation, source switching,
and declared attribution for previous records and push after rotation.
`tests/test_vibe_push.py` covers declared and unidentified payloads, missing
and invalid dedup keys, restricted and excluded redaction, a real hook file
through cache/push/ingest, all three merged-report folds, the report API,
current Mistral launch prices, files left out before the launch, reasoning validation,
source-scoped dedup,
and the speed and quota-spend boundaries. Its cross-machine regression proves that distinct
action IDs with identical nonzero content both survive ingest, while one copied
action ID with different usage dedups across different minted tokens. Further
cases cover malformed HMAC values and raw identities, redaction without a key,
empty files, whole files left out for mixed records, turns and unpriced
models, stored-row and incremental-watermark preservation, whole-file retry after
a model correction, account/key/price reason precedence, rejected and
detail-less fingerprint-skip retries, source-policy skip acknowledgement,
mixed-source row preservation and full recovery, the keyless full-push sequence,
settings snapshots, and the guard that stops an invalid wire key before
transport. `tests/test_push.py` also covers a file left out for its turns alone and its CLI
report. `tests/test_protocol.py` and `tests/test_source_switch.py` cover
protocol 8, the old-server Vibe refusal, and disabled-source ingest/report
behavior.

### 15.6 Retained journal history

Historical import is automatic when `vibe` is in `sources`; the hooks are not
needed for earlier sessions. The root is `$VIBE_HOME/logs/session/unified`, or
`~/.vibe/logs/session/unified` when `VIBE_HOME` is unset. Only the current
v3.2.9+ layout is read. `listing-summary.json` supplies session identity, parent
and root IDs, cwd and session metadata; `meta.json` is the fallback for older
retained root sessions. No cumulative total becomes a call record.

Discovery creates one lazy virtual `SourceUnit` per session. Its fingerprint
covers the relative paths, mtimes and sizes of the listing, meta, `CURRENT`,
journal files and matching hook collector file, and the parent's `CURRENT` for a
session that has a parent. Unchanged sessions use their cached records;
a changed session is parsed and merged with the previous records for that
virtual path. This merge preserves calls whose journal segments rotated away.
A missing journal retains those calls with a warning. Exact replayed events
are counted once. Conflicting action IDs, usage or timestamps raise
`VibeHistoryReadError`, so `scan.py` leaves the previous cache in place.
Model-only conflicts keep the first imported model with a note; later evidence
can resolve an earlier `unknown` model, for calls rotated out of the journal too.

The authoritative call is `core_input` with
`payload.input.command.type = "completion_succeeded"`. Its command supplies
`action_id`, its result supplies usage and finish reason, and
`payload.input.determinism.time_unix_ms` supplies the UTC timestamp. The matching
`action_result` is validated but never counted as another call. An action result
without a core completion is skipped with a note because it has no trustworthy
call timestamp; a core completion without an action result is imported with a
note. Unterminated final lines are ignored, while malformed complete lines and
invalid required fields raise an error. Unknown event types are ignored.

The stable identities are:

```text
message_id = <session_id>:<action_id>
dedup_key  = vibe-history:<session_id>:<action_id>
```

These raw keys stay in the cache for rotation and local dedup; push derives the
keyed wire key from the session ID and action ID in section 15.4 instead of
sending the session-bearing value.

`source="vibe"`, `session_id` and `thread_id` use the session directory's
canonical ID, matching the hook parser's own-session thread rule. Parent and
root IDs remain metadata and do not merge forked, resumed or subagent sessions.
Project, cwd and repo come from listing `entry.metadata.cwd`, with meta
`origin_directory`, `environment.working_directory` and `repository_root` as
fallbacks, through `scan.project_for_cwd`. Missing metadata gives project
`unknown` and a note. The record cache's account UUID, logged cost, reported
cost and request-speed bounds remain null; section 15.4's read-time declaration
supplies the account UUID for reports and push, including previous records
merged after rotation.

Normal local reports do not print Vibe import notes. `--debug` prints them to
stderr, including for JSON reports and reports with no records. Other tools'
import notes and unrelated Python warnings are unchanged.

Token conversion is the same function as the hook parser (`usage_from_payload`),
including all total, cache and reasoning invariants. The journal timestamp is
the record timestamp, so historical day bucketing does not use collector
receipt time. It is the completion commit time, not a request-start/end span.

Model attribution is deliberately conservative. An explicit completion
`model`, `model_id` or `model_name` is used when present; `model_path` is not a
model field. Otherwise, the latest `model_change` checkpoint at or before the
call supplies an inferred model and a warning. Checkpoints are read from the
journal and from `chunks/*.json`, which has the public history from the session's
first entry after the journal has rotated.

A call with no checkpoint before it gets a model in two cases, and only when
`chunks/` starts at or before the call and has no model change and no rewind:

- A root session's calls get its `active_model`, under the provider's name from
  `meta.json` when that file names the same alias.
- A subagent's calls get the parent's model at that instant, when the parent's
  history gives the child's agent type as generic or the built-in `explore`.
  Neither sets a model. Any other type may, as may an `explore.toml` in
  `$VIBE_HOME/agents` or a project's `.vibe/agents`, so those stay `unknown`.

Every other call stays `unknown`. A change names the new model and not the one
before it, so calls before the first change stay `unknown`. `projection-state`'s
`agent_config.completion.model` is not used, because it keeps the old model after
a switch, nor is the current default in `config.toml`. Vibe 3.2.9 writes no
checkpoint for a switch before the first turn, when no call has been made, or
when a reopened session's model no longer fits the configuration; the second case
is not detected. Import notes count each kind of attribution.

The session's cumulative `totalTokens`/`total_tokens` is used only for a
coverage check. If the merged records' token total differs, the warning prints
both totals and says rotation or the hook cutoff may explain the difference.
This makes missing history visible without inventing replacement calls.

Hook overlap uses a coverage boundary, not fuzzy matching. For each session,
the matching collector file supplies the earliest `pre_llm` receipt. Journal
calls before that instant are imported; calls at or after it are left to the
hook collector and counted in a note. The same cutoff applies to previous cache
entries when a new hook event arrives. A collector with no pre event, or with a
post event before the first pre event, has no safe boundary: history parsing
raises an error with a note and leaves its previous cache intact. This can leave
a gap if the collector misses a call; it does not claim complete coverage.
Collector files must remain append-only so the boundary stays recoverable.

Historical records with the section 15.4 declaration push to a protocol 8
server; unidentified records remain local under the push account guard. The
external-tool archive guard and Claude-only pull keep them out of archive and
`-A` paths. Journal response parts, tool contents, prompts and transcript
contents are read as part of JSON parsing but are never projected into
`UsageRecord` or the cache.
